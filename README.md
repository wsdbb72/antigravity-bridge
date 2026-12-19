# WorkBuddy Bridge

Antigravity（规划决策）→ WorkBuddy Code CLI（编码执行）的 MCP 桥接服务器。

Antigravity 通过 MCP 工具委派编码/审码任务，桥调用本机 `codebuddy` CLI（headless）执行，回传精简结论并记录台账。

## 功能特性

- **MCP stdio server**：4 个工具 —— `workbuddy_run_task` / `workbuddy_set_models` / `workbuddy_get_models` / `workbuddy_read_ledger`
- **故障分类恢复**：硬限流（沿回退链换模型）、软过载（同模型延迟重试）、网络抖动（退避重试）、认证失败
- **限流记忆**：近期被限流的模型 10 分钟内自动跳过
- **模型别名归一化**：`ds` / `deepseek` / `dsv41flash` 等别名自动映射
- **配置热加载**：改 `config.json` 即时生效，无需重启
- **执行台账**：`LEDGER.md` 追加式记录每次执行（模型轨迹/状态/耗时/session），跨会话可查
- **报告落盘**：完整结果存 `reports/`，回传按 `detail` 分级（brief ≤800 字 / full 全文）
- **误判防护**：长成功报告中的 429/SSL 字样不会触发错误的模型切换

## 安装

依赖：Python 3.8+、本机已安装并登录 [WorkBuddy Code CLI](https://www.workbuddy.cn)（`codebuddy` 命令可用）。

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

`config.json` 示例：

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

## 文档

完整协议（工具参数、任务类型、故障恢复机制、委派规则模板）见 [PROTOCOL.md](PROTOCOL.md)；粘贴到 Antigravity 新会话的上下文简报见 [ANTIGRAVITY_BRIEF.md](ANTIGRAVITY_BRIEF.md)。

## 版本

v2.4.0
