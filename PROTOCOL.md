# WorkBuddy Bridge（CLI 模式，v2.9.5）

Antigravity（规划端）⇄ MCP 桥 ⇄ **编码执行器 CLI**（headless，双执行器可选）

## 工作方式

- Antigravity 的模型调用工具 `workbuddy_run_task(type, repo_path, instruction, timeout_seconds, model, executor, resume_session, detail, background)`
- `executor` 选执行器：`codebuddy`（WorkBuddy Code CLI，腾讯官方模型通道）或 `opencode`（OpenCode CLI，用户自己的 Anthropic/OpenAI/Google 等凭据）；不传则用配置的默认执行器
- 默认在 `repo_path` 下同步执行（codebuddy: `-p "<提示词>" -y --output-format json`；opencode: `run --auto --archived --format json`），CLI 完毕后结果随工具调用直接返回——无轮询、无信箱
- `background` 为可选布尔参数（默认 `false`）：传 `true` 时不阻塞本次调用，立即返回 `{status:"queued", job_id}`，任务交给分离 worker 进程在后台执行（上限 `background_max_seconds`，默认 6 小时，跨桥/Antigravity 重启存活）；之后用 `workbuddy_poll_jobs` 查询、`workbuddy_cancel_job` 中止。适合预计超过 20-30 分钟的大规模枚举/搜索/构建等长任务
- 运行中/已结束的后台任务如需追加新引导，用 `workbuddy_steer_job(job_id, instruction, timeout_seconds?, model?, background?)`：对 `queued`/`running` 任务先安全取消并取回已捕获的 `session_id`，对终态任务直接复用其 session，再以原任务的 `type`、`repo_path`、`executor` 和拼接后的新指令启动续跑任务（默认后台，返回新 `job_id`、`steered_from`、`resumed_session`；`background=false` 同步执行）
- **Phanthy Code Launcher（pcl）接入（v2.9.4，v2.9.5 加固）**：`phanthy_launcher_*` 模型（如 `phanthy_launcher_compatible/deepseek-v4.1-flash-1214`、`phanthy_launcher_compatible/glm-5.3-flash`）由 `pcl opencode run --standalone --auto --archived --format json ...` 启动（`--standalone` 避免连本机常驻 `opencode serve --service` 导致代理端口/`OPENCODE_CONFIG_CONTENT` 丢失而 `ECONNREFUSED`），子进程 `PATH` 强制前置 `~/.opencode/bin` 与 `~/.local/bin`；也支持 `pcl:<name>` 简写归一化为 `phanthy_launcher_compatible/<name>`。普通 `opencode/*`、`opencode-go/*` 仍直接调用 `opencode run`，不增加启动开销；`DEFAULT_CONFIG`/本机默认 5 级优先级链为：`opencode/deepseek-v4.1-flash-free` → `phanthy_launcher_compatible/deepseek-v4.1-flash-1214` → `opencode-go/deepseek-v4.1-flash` → `phanthy_launcher_compatible/glm-5.3-flash` → `opencode-go/glm-5.3-flash`（`general` 槽仍为 `opencode-go/hy4-flash`）
- 运维排障用 `workbuddy_maintain(action)`：`diagnose`（版本、executor、CLI 二进制存在且可执行探测、近期限流、活跃/僵尸 job 计数、`jobs/` 与 `reports/` 文件数/字节数）、`reconcile_jobs`（回收超过 15 秒且 PID 已死/身份不匹配的 `queued`/`running` 僵尸任务为 `status="error"`、`error="worker_exited_unexpectedly"`）、`prune`（清理 7 天前终态 job，以及超过 14 天且超出最新 200 份的历史报告）、`clear_rate_limits`（同步清空内存与 `rate_limits.json` 并返回清理条数）
- 任务提示词按 type 模板生成（write_code → 实现+自验证；review_code → 分级评审报告；general → 自由执行）
- `model` 为可选参数，按执行器各自的别名表解析，不传则用该执行器配置的默认模型；codebuddy 显式传入的模型不受限流记忆跳过；opencode 开启 `opencode_prefer_free_when_available`（默认 `true`）时，即使显式传 `opencode-go/deepseek-v4.1-flash`，只要 free 未冷却也会先尝试 `opencode/deepseek-v4.1-flash-free`，free 429 时无缝回退 ds4.1 并保留 `resume_session`

## 依赖

- `codebuddy` CLI：本机独立二进制 `~/.local/bin/codebuddy`（v2.191.3）；登录：`codebuddy` 交互模式 `/login`
- `opencode` CLI（可选执行器）：`~/.opencode/bin/opencode`（v2.6.5）；登录：`opencode auth login`
- Antigravity MCP 配置：`~/.gemini/config/mcp_config.json` 中的 `workbuddy-bridge`（timeoutSeconds 600）
- CLI 全局设置：`~/.codebuddy/settings.json`（reasoningEffort=max、alwaysThinkingEnabled、contextWindow=1m）

## 故障分类与恢复（桥内实现，v2.1）

| 故障类型 | 识别特征 | 恢复策略 |
|---|---|---|
| 模型被拒/不可用 | 400 `Account.TrainingNotAllowed`、`allow paid endpoints that train`、`trains on request data`、model not found/unavailable、`Invalid model reference`、`pcl CLI not found`、Phanthy 未登录/积分不足/402、`missing_or_expired_plan`、`免费用户不支持使用 CLI`、`provider.quota` 等 | 记入限流记忆（冷却至少 3600 秒），立即沿**回退链**换下一个模型重试；缺省解析 opencode 模型时过滤 `contributor` 模型（显式传入才使用）；`pcl` 缺失可无缝回退到下一级非 Phanthy 模型 |
| 硬限流（额度/频率） | 429 / 限流 / quota / 使用量已超出（含 exit 0 的错误文本） | 沿**回退链**逐个换模型立即重试 |
| 软过载（瞬时） | overloaded / busy / 过载 / 繁忙 | 同模型延迟 5s 重试一次，仍失败再沿链换 |
| 本机网络抖动 | connection refused/reset、DNS、fetch failed、ETIMEDOUT 等 | **同模型**退避重试（3s/8s）；重试预算耗尽后**继续沿链换模型**（不同模型不同后端）；`phanthy_launcher_*` 输出明确含 `ECONNREFUSED` 时不重试，快进回退下一级 |
| 认证缺失 | Authentication required / /login | 不重试，返回 auth_required 提示 |
| 其他错误 | — | 不盲目重试，如实上报 |
| 超时 | 时间预算耗尽（`status=="timeout"` 优先于错误文本） | 返回 timeout 并给出拆步建议；即使结果文本提到 429/SSL 也不误判为限流/网络 |

- **限流记忆（v2.9.3 跨进程共享）**：到期时刻原子写入同目录 `rate_limits.json`（已加入 `.gitignore`），MCP 主进程与所有 `background=true` 独立 worker 共享精准到期时刻，读取时自动清除过期条目，`workbuddy_maintain(action="clear_rate_limits")` 同步清空文件；无可用重置时间时回退 TTL（默认 10 分钟，模型被拒至少 60 分钟），解析相对冷却字段 `retryAfterMs`/`retry_after_ms`（毫秒）与 `retryAfter`/`retry_after`/`Retry-After`（秒）并限制在 5 秒~86400 秒
- **opencode 自动切回高优先级模型（v2.9.4 五级链）**：候选链按 `opencode_default_model` → `opencode_fallback_models` 优先级排序（默认 free → Phanthy ds4.1-1214 → opencode-go ds4.1 → Phanthy glm-5.3-flash → opencode-go glm-5.3-flash），跳过整条链中所有仍在冷却的模型，选中第一个未冷却者；全部冷却时选最早到期者诚实尝试；任何模型冷却到期后，下一次调用或重试循环下一轮都会立刻切回最高优先级，不黏在低优先级回退模型；`opencode_prefer_free_when_available` 默认 `true`，目标为 ds4.1 且 free 可用时自动优先 free 并把 ds4.1 放在回退链首位
- 时间预算耗尽或 CLI 超时直接返回 timeout，不降级重跑；保留 `partial_output`、`session_id` 与 `resume_session` 供续用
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
| 回程瘦身 | `detail` 参数：`auto`（默认）= write_code/general 返回精简摘要（前 12 行且不超过 `brief_max_chars`，默认 400 字、可配 100~4000，单行超长内容也强制截断并附省略提示；优先保留核心结论、改动文件与验证结果），review_code 返回全文；可显式 brief/full 覆盖。完整报告始终落盘 `reports/<YYYYMMDD-HHMMSS>-<毫秒段>-<type>.md`（毫秒段防同秒覆盖），返回值带 `full_report_path` 供按需查阅 |
| 去程省重复理解 | `resume_session` 参数：传上次返回的 session id，CLI 以 `-r` 续用会话，执行端保留项目上下文。续用尝试失败（会话失效等）自动降级为新会话重试，再走正常故障恢复 |
| 会话链 | 返回值始终带 `resume_session`（= 本次 session_id），规划端直接透传给下一步即可 |
| 报告纪律 | 三类任务的提示词模板均强制"结论先行 + 行数上限（20-25 行）+ 不粘贴大段代码" |

## 模型配置管理

配置文件：`/Users/julao/AGENT/workbuddy-bridge/config.json`（**热加载**，改完立即生效，无需重启）。**两个执行器各自维护独立的默认模型与回退链**（模型命名空间不同）：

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
  "opencode_model_slots": {
    "code": "opencode/deepseek-v4.1-flash-free",
    "general": "opencode-go/hy4-flash",
    "free": "opencode/deepseek-v4.1-flash-free"
  },
  "opencode_prefer_free_when_available": true,
  "network_retries": 2,
  "network_backoff_seconds": [3, 8],
  "overload_retry_delay_seconds": 5,
  "rate_limit_memory_minutes": 10,
  "brief_max_chars": 400
}
```

也可以不碰文件，直接对话切换（Antigravity 调桥的 MCP 工具，同样支持别名）：
- `workbuddy_set_models(executor, default_model, fallback_models)` — 切换执行器 / 该执行器的默认模型与回退链，持久化并立即生效
- `workbuddy_get_models` — 查看当前执行器、双方配置与 10 分钟内被限流的模型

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

## 执行器（v2.5 起原生支持 opencode）

两个执行器由同一套故障分类/回退链/台账/报告机制驱动，差异只在命令构造与输出解析：

| | codebuddy | opencode |
|---|---|---|
| 命令 | `codebuddy -p <prompt> -y --output-format json [--model] [-r <session>]` | `opencode run --auto --archived --format json [--model provider/model] [--session ses_x] <prompt>`；`phanthy_launcher_*` 模型改用 `pcl opencode run --standalone --auto --archived --format json ...`（PATH 前置 `~/.opencode/bin`、`~/.local/bin`） |
| 输出 | JSON 事件数组，取最终 result 事件 | NDJSON 事件流，递归提取 `text` 值与 `sessionID` |
| 模型格式 | 官方 ID（见别名表） | `provider/model`（opencode-go/deepseek-v4.1-flash 等） |
| 别名 | 全部口语别名（ds/glm/kimi/...） | **同一套别名复用**：先按 codebuddy 别名表归一化，再对 `opencode models` 实时列表做尾部匹配；另有 provider 别名（claude→anthropic/...）；已含 `/` 的字符串原样透传；`phanthy_launcher_*` 与 `pcl:<name>` 直接放行/归一化 |
| 默认模型 | `default_model` | `opencode_default_model` |
| 回退链 | `fallback_models` | `opencode_fallback_models` |
| 会话续用 | `-r <session_id>` | `--session <session_id>` |
| 限流记忆 | `codebuddy:<model>` | `opencode:<model>`（互不干扰，同存共享 `rate_limits.json`） |

opencode 模型列表每 5 分钟缓存一次（来自 `opencode models` 实时查询）；登录什么通道就有什么模型（当前 OpenCode 官方通道 = `opencode-go/*`，与 codebuddy 官方通道同名）。

### opencode 任务槽位路由（v2.6）

`opencode_model_slots` 配置三个槽位；run_task **不传 model 时先用零成本槽做一次预分类**，再按判断结果指派：

| 槽位 | 触发条件 | 当前配置 |
|---|---|---|
| `code` | 分类器判定为编码任务（写代码/改代码/审代码/跑测试） | `opencode/deepseek-v4.1-flash-free`（当前免费 DeepSeek，编码质量最高） |
| `general` | 分类器判定为非编码杂活（查资料、总结、长文档） | `opencode-go/hy4-flash`（单价最低 + 1M 上下文，输入为主成本约 DeepSeek 一半） |
| `free` | 分类器判定为无脑活（格式转换、简单脚本）→ **直接在免费模型上执行** | `opencode/deepseek-v4.1-flash-free`（零成本槽，当前与 code 槽同模型） |

**预分类防误判**：规划端声明的任务类型可能出错（把编码任务标成 general、把翻译杂活标成 write_code）。桥先花几秒让免费模型按指令内容判断真实类型（code / general / free 三选一），按判断结果路由；返回值带 `routed_by`（`classifier:code` / `classifier:free` / `declared:code` / `explicit`）可审计。

- 分类调用失败/超时/输出不可解析 → **退回按声明类型路由**（原有行为），不会卡死任务
- 分类调用自身零成本（free 槽），耗时计入总 timeout 预算（上限 60s，实际约 3-9s）
- 显式传 model（别名或全 ID）完全跳过分类与槽位路由；开关：`opencode_auto_classify`（默认开），分类超时 `opencode_classify_timeout_seconds`

## 超时与安全

- 同步调用默认 600s、最长 1800s；超时会返回提示而非挂死，建议拆小任务或调大 timeout
- **后台任务（v2.8）**：`background: true` 时桥立即返回 `{status:"queued", job_id}`，任务在分离 worker 进程执行（独立会话组、DEVNULL stdin），上限 `background_max_seconds`（默认 21600 = 6 小时），**跨 Antigravity/桥重启存活**。适用：RAID/机械盘服务器的大规模文件枚举、海量小文件搜索、超长构建等
- **`workbuddy_poll_jobs(job_id?, last_n?)`**：传 `job_id` 返回该任务完整状态与结果（含 `result`、`full_report_path`、`resume_session`、`routed_by`、`model`）；省略 `job_id` 返回最近任务列表，`last_n` 默认 5 并限制在 1..20，列表项只含摘要（`result_summary` 等）不返回完整结果。每次列表轮询会清理 7 天前的终态 job 文件，仍在 `queued`/`running` 的任务不会被删
- **`workbuddy_cancel_job(job_id)`**：把 `queued`/`running` 任务置为 `cancelled` 并终止 worker 及其 CLI 进程组；已终态任务直接返回原状态。终态受保护，后到的 `done`/错误回执不会覆盖 `cancelled`。返回值附带该 job 已捕获的 `session_id` / `resume_session`，便于用 `workbuddy_steer_job` 衔接续跑
- **`workbuddy_steer_job(job_id, instruction, timeout_seconds?, model?, background?)`**：任务进行中用户追加新引导——取消旧任务（或复用已终态任务的 session）→ 以原 `type`/`repo_path`/`executor` 和拼接说明后的新指令启动新任务；后台模式返回新 `job_id` + `steered_from` + `resumed_session`
- **`workbuddy_maintain(action)`**：`diagnose` / `reconcile_jobs` / `prune` / `clear_rate_limits` 运维排障工具，详见上文工作方式
- 大规模枚举类任务的提示词模板会指引执行器「写脚本落盘结果再读摘要」，避免在会话里逐个处理文件烧上下文
- `-y` 跳过常规权限确认（无头模式必需）；高危操作仍会拦截
- 仅在可信本机环境使用；instruction 来自 Antigravity 模型，注意不要把敏感凭据目录作为 repo_path

## 历史

- v1：文件信箱 + WorkBuddy automation 每 10 分钟轮询（WorkBuddy 桌面版无 headless API），已废弃删除
- v2：CLI 直连，同步返回
- v2.1：回退链 / 软硬限流区分 / 限流记忆 / config.json 热加载 / set_models·get_models 工具 / 别名解析
- v2.2：执行台账 LEDGER.md（每次执行自动追加）+ workbuddy_read_ledger 查询工具
- v2.3：效率优化——detail 精简返回 + 完整报告落盘、resume_session 会话续用（失效自动降级）、报告输出纪律
- v2.4：评审修复——① 故障分类加误判防护（done 状态只信任单行输出的开头 40 字符 + 首行成功标志优先，长报告里提到 429/SSL 不再误触发回退重跑）；② 空回退链不再崩溃（set_models 拒绝空链 + 手改坏配置时单次失败如实返回）；③ 超时改为击杀整个进程组（Popen + killpg，CLI 孙进程不再残留）；④ repo_path 预校验（不再误报"CLI 未安装"）、空 instruction 拒绝；⑤ stderr 中的认证提示也能识别；⑥ 报告文件名加毫秒防同秒覆盖；⑦ 限流记忆自动清理；⑧ 客户端断开（BrokenPipe）优雅退出
- v2.5：opencode 执行器支持——`executor` 参数（run_task 每次可选 / set_models 切默认）；双执行器独立默认模型与回退链；opencode 别名复用 codebuddy 别名表 + 实时模型列表尾部匹配；NDJSON 递归提取（text 嵌套在 part 中）；`--session` 会话续用；限流记忆按执行器分键；认证提示按执行器给出对应登录指引。已验证：真实 E2E（默认模型执行 / 会话续用暗号测试 4s 命中）、27 项回归全过
- v2.5.1：opencode 任务槽位路由——`opencode_model_slots`（code/general/free 三槽），run_task 不传 model 时按任务类型自动选槽，`model="free"` 直达零成本槽；`workbuddy_set_models(opencode_slots=...)` 热更新。34 项回归全过 + free 槽真实 E2E 通过
- v2.6：免费模型预分类——不传 model 时先由 free 槽判断任务真实类型再指派（防规划端误标类型）；判定 free 的任务直接在免费模型上执行；分类失败退回声明类型路由；返回值加 `routed_by` 审计字段。双向纠偏真实 E2E 通过（伪 general 编码任务→code 槽、伪 write_code 翻译→free 槽），37 项回归全过
- v2.6.1：**修复 MCP 协议参数字段**——规范中 `tools/call` 的参数字段是 `arguments`，桥原先只读 `args`，导致真实客户端（Antigravity）的每次调用都收到空参数并报 `KeyError: 'repo_path'`。现优先读 `arguments` 并兼容 `args`。（此前自测直接调函数绕过了协议层，所以没暴露）
- v2.6.2：**修复子进程挂死**——执行器 CLI 继承了桥的 stdin（即 MCP 持久连接，永不关闭），`opencode run` 在其中等待 EOF 而永久挂起。所有 CLI 子进程改为 `stdin=DEVNULL`。用「stdin 全程保持开启」的忠实模拟复现并验证修复（7.4s 完成）
- v2.6.3：复检加固——① `opencode models` 查询同样断开 stdin（避免吞掉 MCP 流中的协议报文）；② codebuddy 二进制增加兜底路径 `~/.local/bin/codebuddy`（图形应用启动的桥不加载 `~/.zshrc`，PATH 中没有该目录时会误报“CLI 未安装”）；③ 返回值始终携带实际使用的 `model`（此前仅在发生回退/重试时才带 `attempts`，一次成功时无法审计用了哪个模型）；④ 回归测试与 E2E 脚本纳入仓库 `tests/`，测试与真实配置/台账/报告完全隔离。在「精简 PATH + 系统 Python 3.9」的图形应用环境下双执行器真实 E2E 通过，41 项回归全过
- v2.7.0：超时与限流健壮性——① 超时默认值 600s、上限 1800s（schema 与 handle_call 同步）；② 429 错误文本解析重置时间（支持 UTC+8 / UTC / UTC-5 等），限流记忆使用未来重置时刻、过期或无重置时回退 TTL，`get_models` 返回剩余分钟数；③ free 槽护栏：预分类为 free 但声明 write_code/review_code 时强制改走 code 槽（`routed_by=classifier:free->code`），显式 `model="free"` 仍尊重 free 槽；④ 超时保留已捕获的部分输出并提取 `session_id` 以便续用；⑤ 修复长成功输出中 `/login`、`unauthorized` 等认证关键词的误判（仅在错误退出或短输出时识别为 auth_required）
- v2.8.0：**后台任务模式**——`run_task(background=true)` 立即返回 `job_id`，任务由分离 worker 进程（`--run-job`）执行，上限 `background_max_seconds`（默认 6h），跨桥/Antigravity 重启存活；新工具 `workbuddy_poll_jobs`（查询进度/结果）与 `workbuddy_cancel_job`（杀进程组中止）；执行管线抽取为 `execute_task` 供同步/后台共用（路由/恢复/台账/报告行为一致）；提示词模板增加大规模枚举「脚本落盘」指引。真实 E2E：spawn 0s 返回 → worker 跑完 30s 任务落产物 → poll 全程可见 → cancel 杀进程组；78 项回归全过
- v2.8.1：全量审阅修复——① 超时任务的 `partial_output` 加 4000 字符上限（此前无上限，多话的 CLI 超时前可输出几十万字符直接灌进规划端上下文）；② `poll_jobs` 列表模式改为纯摘要（此前对已完成任务返回完整结果，5 条 ≈ 20k 字符/次），完整结果仅在指定 job_id 时返回；③ 超时提示文案不再硬编码 "(max 1800)"（对后台任务不适用），改为同时提示同步上限与后台模式；④ background spawn 预校验 executor（错值 fail fast，不再等到 worker 启动才报错）；⑤ poll 时自动清理 7 天前的已完结 job 文件。83 项回归全过
- v2.8.2：回归测试补齐与安全加固——① `_classify` 对 `status=="timeout"` 始终优先返回 `timeout`（结果文本含 429/SSL 也不误判回退或写限流记忆）；② `run_task` 带 `resume_session` 超时直接保留 `partial_output`/`session_id`，不降级重跑；③ 显式 `model`（`explicit_model=True`）不被限流记忆静默跳过；④ `make_brief` 对超长单行也截断到 800 字以内并附省略提示；⑤ job_id 路径穿越拒绝（`_validate_job_id`/`_job_path` 抛 `ValueError`），job 状态更新加锁且终态不可被后到写入覆盖；⑥ `poll_jobs` 的 `last_n` 限制 1..20，清理旧 job 只删终态、保留 running；⑦ `set_models` 拒绝非列表 `fallback_models` 与 opencode `default_model="auto"`；⑧ MCP 入口非法 JSON 返回 `-32700`、非 dict JSON 返回 `-32600` 不崩溃。文档同步当前槽位/后台与报告命名
- v2.9.0：三项增强——① 规避 contributor 需训练授权模型（opencode 尾部/模糊匹配默认过滤含 `contributor` 的模型，显式指定才尊重）+ 故障分类新增 `model_rejected`（识别 `400 Account.TrainingNotAllowed`、`allow paid endpoints that train`、`trains on request data`、model not found/unavailable 等），记入限流记忆冷却至少 3600s 并立即切换回退链；② 任务进行中追加新引导——`_run_once` 支持 `on_progress` 实时从 JSON/JSONL 捕获 session id，后台 worker 实时持久化 `session_id` 并记录 `cli_pgid`，`cancel_job` 返回 `session_id`/`resume_session`，新增 `workbuddy_steer_job`；③ 新增 `workbuddy_maintain`（`diagnose` / `reconcile_jobs` / `prune` / `clear_rate_limits`）。离线回归补齐至 126 项断言
- v2.9.1：进一步压缩回程上下文——新增可配置项 `brief_max_chars`（默认 400，合法范围 100~4000，`load_config` 越界/非法值自动归一化回落到 400），`make_brief` 默认上限由 800 降为 400 字（保留前 12 行与核心结论/改动文件/验证结果，超限附省略提示），review_code 与 `full_report_path` 完整报告落盘行为不变。离线回归补充至 132 项断言（默认 400 截断、配置覆盖、100/4000 边界与非法值回落）
- v2.9.2：修复多对话/并行调用共享单 stdio 桥进程时的串行队头阻塞与 MCP 31m40s 超时问题——`main()` 将 `tools/call` 分发至独立工作线程并发执行，`_emit()` 加 stdout 写锁，`RATE_LIMIT_MEMORY`/`_OPENCODE_MODELS_CACHE` 加 `_STATE_LOCK`；新增 MCP `notifications/cancelled` 取消传播，客户端超时或取消时立即置位请求级取消事件并终止对应 CLI 子进程树，避免孤儿任务继续占用资源。离线回归补充至 134 项断言
- v2.9.3：限流恢复后自动切回与跨进程记忆——① `parse_rate_limit_reset` 新增解析 OpenCode 429 相对冷却字段 `retryAfterMs`/`retry_after_ms`（毫秒）与 `retryAfter`/`retry_after`/`Retry-After`（秒），限制 5~86400 秒返回 `now+seconds` 墙钟到期时间戳；② 新增 `RATE_LIMITS_PATH`（默认 `rate_limits.json`，`clear_rate_limits` 同步清空），`_load_rate_limits`/`_save_rate_limits` 以 `_STATE_LOCK` + 临时文件原子替换共享到期时刻给 MCP 主进程与后台 worker，读取自动清除过期条目；③ `run_task`（opencode）按 `opencode_default_model`→`opencode_fallback_models` 构造候选链并跳过所有仍在冷却的模型，全部冷却时选最早到期者，冷却到期后下次调用/重试下一轮立刻切回最高优先级；新增 `opencode_prefer_free_when_available`（默认 `True`），目标为 ds4.1 且 free 可用时自动优先 free 并将 ds4.1 置于回退链首位，free 再次 429 无缝回退并保留 `resume_session`。离线回归补充至 148 项断言
- v2.9.5：修复 `pcl opencode run` 实测两问题——① `_run_once` 对 Phanthy 模型启动 pcl 时强制加 `--standalone`（否则 `opencode run` 默认连本机常驻 `opencode serve --service`，不继承 pcl 注入的本地代理端口与 `OPENCODE_CONFIG_CONTENT`，必报 `ECONNREFUSED`；普通 `opencode/*`、`opencode-go/*` 不改变命令）；② `_classify` 将 Phanthy CLI 402 免费套餐限制 `missing_or_expired_plan` / `免费用户不支持使用 CLI，请升级到付费套餐后重试。` / `provider.quota` 归为 `model_rejected`（写冷却记忆并立即无缝回退 `opencode-go/deepseek-v4.1-flash`，冷却到期或 `clear_rate_limits` 后自动切回）；`phanthy_launcher_*` 输出明确含 `ECONNREFUSED` 时不再消耗网络重试，直接回退下一级。`SERVER_VERSION = "2.9.5"`，离线回归补充至 180 项断言
- v2.9.4：Phanthy Code Launcher（pcl）接入 opencode 路由与回退链——① 新增 `_pcl_bin()`（`shutil.which("pcl")` + `~/.local/bin/pcl` / `~/.local/share/node/bin/pcl`）、`_is_phanthy_model()`（`phanthy_launcher_*` 或 `pcl:` 简写）与 `_normalize_phanthy_model()`（`pcl:<name>` → `phanthy_launcher_compatible/<name>`）；`_run_once` 对 Phanthy 模型改用 `[pcl, "opencode", "run", "--auto", "--archived", "--format", "json", ...]` 并把 `~/.opencode/bin`、`~/.local/bin` 前置到子进程 `PATH`，普通 `opencode/*`、`opencode-go/*` 仍直连 `opencode`；`resolve_opencode_model` 对 Phanthy/`pcl:` 直接放行；② `_classify` 将 `Invalid model reference`、`pcl CLI not found`、Phanthy 未登录/积分不足/402 等归为 `model_rejected`，触发冷却记忆并自动回退下一级；③ 默认 5 级优先级链为 `opencode/deepseek-v4.1-flash-free` → `phanthy_launcher_compatible/deepseek-v4.1-flash-1214` → `opencode-go/deepseek-v4.1-flash` → `phanthy_launcher_compatible/glm-5.3-flash` → `opencode-go/glm-5.3-flash`，多级冷却跳过与到期自动切回完整生效（`general` 槽保持 `opencode-go/hy4-flash`）；`SERVER_VERSION = "2.9.4"`，离线回归补充至 173 项断言
