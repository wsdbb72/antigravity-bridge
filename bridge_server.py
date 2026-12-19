#!/usr/bin/env python3
"""
WorkBuddy Bridge (CLI mode) - MCP stdio server for Google Antigravity.

Delegates coding tasks from Antigravity to WorkBuddy Code CLI (codebuddy)
in headless mode. Tasks run synchronously; the tool call returns when the
CLI finishes.

Features:
- Model alias resolution (ds / dsv41flash / deepseek-flash / ... -> official IDs)
- Failure classification & recovery:
    * rate limit (quota)   -> walk a fallback model chain
    * overload (transient) -> retry same model once after a short delay
    * network errors       -> retry same model with backoff
    * auth / other         -> no blind retry, report as-is
- Session resume (`resume_session`): continue a previous CLI session so the
  executor keeps its project understanding; stale sessions auto-degrade.
- Result economy (`detail`): brief summary by default, full report saved to
  reports/ and referenced via full_report_path.
- Execution ledger: every run is appended to LEDGER.md (queryable via
  workbuddy_read_ledger).
- Rate-limit memory: recently rate-limited default model is skipped on
  the next task to avoid a doomed first attempt (TTL configurable).
- Hot-reloadable config: config.json next to this script, or switch at
  runtime via the workbuddy_set_models tool.
"""

import json
import os
import re
import signal
import subprocess
import sys
import time

PROTOCOL_VERSION = "2024-11-05"
CODEBUDDY_BIN = "codebuddy"
BRIDGE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BRIDGE_DIR, "config.json")
LEDGER_PATH = os.path.join(BRIDGE_DIR, "LEDGER.md")

DEFAULT_CONFIG = {
    "default_model": "deepseek-v4.1-flash",
    "fallback_models": ["glm-5.3-flash", "kimi-k3"],
    "network_retries": 2,
    "network_backoff_seconds": [3, 8],
    "overload_retry_delay_seconds": 5,
    "rate_limit_memory_minutes": 10,
}

RATE_LIMIT_HARD_SIGNS = ("rate limit", "rate-limit", "ratelimit", "429",
                         "quota", "too many requests", "超出频率限制",
                         "使用量已超出", "额度")
RATE_LIMIT_SOFT_SIGNS = ("overloaded", "overload", "server busy", "繁忙",
                         "过载", "高负载", " capacity")
NETWORK_SIGNS = ("connection refused", "connection reset", "connection closed",
                 "econnrefused", "econnreset", "econnaborted", "epipe",
                 "enotfound", "getaddrinfo", "dns", "network unreachable",
                 "socket hang up", "fetch failed", "etimedout", "timed out",
                 "tls handshake", "ssl", "unreachable", "offline",
                 "网络连接", "网络错误", "网络异常", "检查网络", "连接失败",
                 "连接超时", "断网")

RATE_LIMIT_MEMORY = {}  # model_id -> monotonic timestamp of last rate limit

# ---------------------------------------------------------------- config ---

def load_config():
    """Hot-reload config.json; fall back to defaults on any problem."""
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            user_cfg = json.load(f)
        for k, v in user_cfg.items():
            if k in cfg:
                cfg[k] = v
    except Exception:
        pass
    if not isinstance(cfg["fallback_models"], list):
        cfg["fallback_models"] = list(DEFAULT_CONFIG["fallback_models"])
    return cfg


def save_config(cfg):
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)

# ------------------------------------------------------------ model alias ---

OFFICIAL_MODELS = [
    "deepseek-v4.1-flash", "glm-5.3-flash", "glm-5.3", "glm-5.2",
    "kimi-k3", "kimi-k2.6", "kimi-k2.8-preview",
    "gpt-5.5", "gpt-5.4", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
    "gpt-6-astra", "gemini-3.5-flash", "hy4-preview", "hy3",
    "default-model", "fast-model", "balanced-model", "primary-model", "deep-model",
]

MODEL_ALIASES = {
    "ds": "deepseek-v4.1-flash", "dsflash": "deepseek-v4.1-flash",
    "ds41": "deepseek-v4.1-flash", "dsv4": "deepseek-v4.1-flash",
    "dsv41": "deepseek-v4.1-flash", "dsv41flash": "deepseek-v4.1-flash",
    "dsv41f": "deepseek-v4.1-flash", "deepseek": "deepseek-v4.1-flash",
    "deepseekflash": "deepseek-v4.1-flash", "deepseekv4": "deepseek-v4.1-flash",
    "deepseek41": "deepseek-v4.1-flash", "deepseek41flash": "deepseek-v4.1-flash",
    "deepseekpro": "deepseek-v4.1-flash", "dspro": "deepseek-v4.1-flash",
    "深度求索": "deepseek-v4.1-flash", "深度": "deepseek-v4.1-flash",
    "glm": "glm-5.3", "glm53": "glm-5.3", "chatglm": "glm-5.3",
    "智谱": "glm-5.3", "zhipu": "glm-5.3",
    "glmflash": "glm-5.3-flash", "glm53flash": "glm-5.3-flash",
    "glm53f": "glm-5.3-flash", "智谱flash": "glm-5.3-flash",
    "glm52": "glm-5.2",
    "kimi": "kimi-k3", "k3": "kimi-k3", "kimi3": "kimi-k3",
    "月之暗面": "kimi-k3", "月暗": "kimi-k3",
    "k26": "kimi-k2.6", "kimi26": "kimi-k2.6",
    "k28": "kimi-k2.8-preview", "kimi28": "kimi-k2.8-preview",
    "kimi28preview": "kimi-k2.8-preview",
    "gpt": "gpt-5.5", "openai": "gpt-5.5", "gpt55": "gpt-5.5",
    "gpt54": "gpt-5.4",
    "gpt56": "gpt-5.6-sol", "sol": "gpt-5.6-sol",
    "terra": "gpt-5.6-terra", "luna": "gpt-5.6-luna",
    "gpt6": "gpt-6-astra", "astra": "gpt-6-astra",
    "gemini": "gemini-3.5-flash", "geminiflash": "gemini-3.5-flash",
    "gemini35": "gemini-3.5-flash", "谷歌": "gemini-3.5-flash",
    "google": "gemini-3.5-flash",
    "混元": "hy4-preview", "hy4": "hy4-preview",
    "auto": None, "default": None, "默认": None,
}
_NORM_TRANS = str.maketrans("", "", " -._")
_OFFICIAL_BY_NORM = {m.translate(_NORM_TRANS).lower(): m for m in OFFICIAL_MODELS}


def resolve_model(model):
    """Normalize a user-supplied model nickname to an official CLI model ID.
    Returns None for 'auto/default', the original string if unrecognized."""
    if not model:
        return None
    m = model.strip()
    if m.lower().startswith("custom-local:"):
        return m  # cc-switch provider: pass through untouched, excluded from fallback
    n = m.translate(_NORM_TRANS).lower()
    if n in MODEL_ALIASES:
        return MODEL_ALIASES[n]
    if n in _OFFICIAL_BY_NORM:
        return _OFFICIAL_BY_NORM[n]
    return m

# ------------------------------------------------------------- prompting ---

TYPE_PROMPTS = {
    "write_code": (
        "在当前项目目录中完成以下编码任务：\n{instruction}\n\n"
        "要求：动手实现（可直接读写文件、执行命令）；改动前先理解项目结构与相关代码；"
        "完成后自行验证（如有测试/构建命令则运行）。\n"
        "报告格式（务必精炼，全文不超过 25 行）：第一行一句话结论；"
        "然后列出改动文件（路径 + 一句话说明）；最后验证结果。不要粘贴大段代码。"
    ),
    "review_code": (
        "对当前项目进行代码评审。评审范围与重点：\n{instruction}\n\n"
        "输出中文评审报告：按 阻断/严重/一般/建议 四级列出问题，"
        "每条附具体文件路径与行号、问题说明（一两句话）、修复建议（一句话）；"
        "第一行给总体结论。只列真实存在的问题，不要凑数，不要粘贴大段代码。"
    ),
    "general": (
        "{instruction}\n\n完成后用中文摘要：第一行一句话结论，然后要点逐条列出，"
        "全文不超过 20 行，不要粘贴大段输出。"
    ),
}


def compose_prompt(task_type, instruction):
    tpl = TYPE_PROMPTS.get(task_type)
    if tpl is None:
        raise ValueError("type must be one of: write_code, review_code, general")
    return tpl.format(instruction=instruction)

REPORTS_DIR = os.path.join(BRIDGE_DIR, "reports")

BRIEF_MAX_CHARS = 800
BRIEF_MAX_LINES = 12


def make_brief(text):
    """Compact summary for the planning model: first lines only."""
    text = (text or "").strip()
    lines = text.splitlines()
    brief_lines = []
    used = 0
    for ln in lines[:BRIEF_MAX_LINES]:
        brief_lines.append(ln)
        used += len(ln) + 1
        if used >= BRIEF_MAX_CHARS:
            break
    brief = "\n".join(brief_lines)
    if len(brief) < len(text):
        brief += "\n…（已精简，完整报告见 full_report_path）"
    return brief


def save_report(text, task_type):
    """Persist the full CLI report to a file; return its path."""
    try:
        os.makedirs(REPORTS_DIR, exist_ok=True)
        ts = time.strftime("%Y%m%d-%H%M%S")
        # millisecond suffix avoids same-second collisions between reports
        path = os.path.join(REPORTS_DIR, "%s-%03d-%s.md" % (ts, int(time.time() * 1000) % 1000, task_type))
        with open(path, "w", encoding="utf-8") as f:
            f.write(text or "(空)")
        return path
    except Exception:
        return None

# ------------------------------------------------------------- execution ---

def _run_once(prompt, repo_path, timeout, model, resume=None):
    started = time.time()
    cmd = [CODEBUDDY_BIN, "-p", prompt, "-y", "--output-format", "json"]
    if model:
        cmd += ["--model", model]
    if resume:
        cmd += ["-r", resume]
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=repo_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,  # own process group: allows killing the whole tree
        )
    except FileNotFoundError:
        return {"status": "error", "message": "codebuddy CLI not found on PATH. Install: npm install -g @tencent-ai/codebuddy-code"}
    except PermissionError:
        return {"status": "error", "message": "repo_path is not accessible: %s" % repo_path}

    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # kill the whole process group: the CLI spawns grandchildren that a
        # plain proc.kill() would leave behind, still burning CPU/tokens
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            proc.communicate(timeout=5)
        except Exception:
            pass
        return {
            "status": "timeout",
            "duration_seconds": round(time.time() - started),
            "message": (
                "Task did not finish within %ds. The CLI process tree was terminated. "
                "Split the task into smaller steps, or increase timeout_seconds (max 540)."
                % timeout
            ),
        }

    duration = round(time.time() - started)
    out = (out or "").strip()
    err = (err or "").strip()
    parsed = None
    try:
        parsed = json.loads(out)
    except Exception:
        pass

    if isinstance(parsed, list):
        # codebuddy --output-format json emits an event stream array;
        # extract only the final "result" event.
        result_text, is_error, session_id = None, proc.returncode != 0, None
        for ev in reversed(parsed):
            if isinstance(ev, dict) and ev.get("type") == "result":
                result_text = ev.get("result")
                is_error = bool(ev.get("is_error"))
                session_id = ev.get("session_id")
                break
        if result_text is None:
            result_text = out or err or "(no output)"
    elif isinstance(parsed, dict):
        result_text = parsed.get("result") or parsed.get("resultText") or json.dumps(parsed, ensure_ascii=False)
        is_error = parsed.get("is_error") or parsed.get("isError") or False
        session_id = parsed.get("session_id") or parsed.get("sessionId")
    else:
        result_text = out or err or "(no output)"
        is_error = proc.returncode != 0
        session_id = None

    # auth prompt can surface on stderr when JSON parsing fails entirely
    combined = (result_text + "\n" + err).lower()
    if "authentication required" in combined or "/login" in combined:
        return {
            "status": "auth_required",
            "duration_seconds": duration,
            "message": "WorkBuddy Code CLI 未登录。请在终端运行 `codebuddy` 进入交互模式后执行 /login 完成认证。",
        }

    return {
        "status": "error" if is_error else "done",
        "duration_seconds": duration,
        "session_id": session_id,
        "result": result_text,
    }


FAILURE_HEAD_WINDOW = 120   # error-status texts: signatures trusted in this prefix
FAILURE_DONE_HEAD_WINDOW = 40  # done-status texts: genuine CLI errors START with the error
FAILURE_TEXT_MAX = 300      # ...and only in one-liner-sized outputs (genuine CLI errors)
SUCCESS_HEAD_SIGNS = ("成功", "完成", "结论", "正常", "✅", "✓", "passed", "done", " ok")


def _classify(result):
    """Classify an attempt. Returns one of:
    'rate_limit_hard', 'rate_limit_soft', 'network', 'auth', 'other',
    'timeout', or None for success.

    False-positive guard: a successful output that merely *mentions*
    429/SSL/额度 (e.g. a review report discussing rate limiting) must not be
    misclassified and re-run. For status "done" we only trust failure
    signatures in the head of a one-liner-sized text — genuine CLI errors
    (rate limit / network / overload) are all short single lines."""
    if result.get("status") == "auth_required":
        return "auth"
    status = result.get("status")
    text = (result.get("result") or result.get("message") or "").strip()
    lower = text.lower()

    if status in ("error", "timeout"):
        if any(s.lower() in lower for s in RATE_LIMIT_SOFT_SIGNS):
            return "rate_limit_soft"
        if any(s.lower() in lower for s in RATE_LIMIT_HARD_SIGNS):
            return "rate_limit_hard"
        if any(s.lower() in lower for s in NETWORK_SIGNS):
            return "network"
        if status == "timeout":
            return "timeout"
        return "other"

    # status == "done": CLI sometimes emits errors with exit 0 / is_error=false,
    # but then the text STARTS with the error and is a one-liner. Trust
    # signatures only in a tight head window of a short output. A success
    # marker in the first line (conclusion-first reporting) overrides:
    # a false positive would waste a re-run, but a false negative would
    # hand a failure back as if it were a good result — asymmetric cost.
    if len(text) <= FAILURE_TEXT_MAX:
        first_line = lower.splitlines()[0] if lower else ""
        if any(s in first_line for s in SUCCESS_HEAD_SIGNS):
            return None
        head = lower[:FAILURE_DONE_HEAD_WINDOW]
        if any(s.lower() in head for s in RATE_LIMIT_SOFT_SIGNS):
            return "rate_limit_soft"
        if any(s.lower() in head for s in RATE_LIMIT_HARD_SIGNS):
            return "rate_limit_hard"
        if any(s.lower() in head for s in NETWORK_SIGNS):
            return "network"
    return None  # success


def run_codebuddy(prompt, repo_path, timeout, model=None, fallback_chain=None, resume=None):
    """Run with failure classification and recovery. All recovery attempts
    share the `timeout` budget. Strategy:
      - hard rate limit  -> next model in fallback chain (immediately)
      - soft overload    -> retry same model once after a short delay, then chain
      - network errors   -> retry same model with backoff (network_retries)
      - auth / other     -> stop, report
    `resume` continues a previous CLI session (saves the executor from
    re-understanding the project); it is dropped after the first failed
    attempt in case the session no longer exists.
    Models rate-limited recently are remembered so the auto-default can skip
    them on the next task."""
    cfg = load_config()
    if not model:
        model = cfg.get("default_model")
    skipped_primary = None
    ttl = float(cfg.get("rate_limit_memory_minutes", 10)) * 60
    now = time.monotonic()
    # prune stale rate-limit memory entries
    for m in [m for m, t in RATE_LIMIT_MEMORY.items() if now - t >= ttl]:
        del RATE_LIMIT_MEMORY[m]
    if model in RATE_LIMIT_MEMORY:
        chain_all = fallback_chain if fallback_chain is not None else cfg.get("fallback_models", [])
        if chain_all:  # empty chain -> keep the default, let it fail honestly
            skipped_primary = model
            model = chain_all[0]
            fallback_chain = chain_all[1:]

    deadline = time.time() + timeout
    attempts = []
    net_retries = 0
    max_net_retries = int(cfg.get("network_retries", 2))
    backoffs = cfg.get("network_backoff_seconds", [3, 8])
    overload_delay = float(cfg.get("overload_retry_delay_seconds", 5))
    overload_retried = False
    full_chain = fallback_chain if fallback_chain is not None else cfg.get("fallback_models", [])
    chain = [m for m in full_chain if m != model]
    resume_active = resume
    result = None

    while True:
        remaining = int(deadline - time.time())
        if remaining < 20:
            result = {
                "status": "timeout",
                "duration_seconds": round(time.time() - (deadline - timeout)),
                "message": ("Time budget exhausted during recovery attempts (%d tries done). "
                            "Split the task into smaller steps or increase timeout_seconds." % len(attempts)),
            }
            break

        result = _run_once(prompt, repo_path, remaining, model, resume=resume_active)
        kind = _classify(result)
        attempts.append({
            "model": model,
            "status": result.get("status"),
            "class": kind or "success",
            "duration_seconds": result.get("duration_seconds"),
            "resumed": bool(resume_active),
        })
        if kind is not None and resume_active:
            # The resumed session is stale/gone (or failed for a transient
            # reason): drop it and retry once as a fresh session.
            resume_active = None
            if kind != "auth":
                if kind in ("rate_limit_hard", "rate_limit_soft"):
                    RATE_LIMIT_MEMORY[model] = time.monotonic()
                continue

        if kind is None:
            break  # success
        if kind == "auth":
            break
        if kind in ("rate_limit_hard", "rate_limit_soft"):
            RATE_LIMIT_MEMORY[model] = time.monotonic()
        if kind == "rate_limit_hard":
            if chain:
                model = chain.pop(0)
                continue
            break
        if kind == "rate_limit_soft":
            if not overload_retried:
                overload_retried = True
                time.sleep(min(overload_delay, max(remaining - 20, 0)))
                continue
            if chain:
                model = chain.pop(0)
                continue
            break
        if kind == "network":
            if net_retries < max_net_retries:
                delay = min(backoffs[min(net_retries, len(backoffs) - 1)], max(remaining - 20, 0))
                net_retries += 1
                if delay > 0:
                    time.sleep(delay)
                continue
            # retries exhausted: a different model hits a different backend,
            # so keep walking the fallback chain before giving up
            if chain:
                model = chain.pop(0)
                continue
            break
        break  # other / hung

    if skipped_primary:
        result["primary_skipped"] = skipped_primary
        result["primary_skipped_reason"] = "最近被限流，跳过首次尝试直接用回退链"
    if len(attempts) > 1:
        result["attempts"] = attempts
        result["recovery"] = {
            "model_fallback": len(set(a["model"] for a in attempts)) > 1,
            "network_retries": net_retries,
            "overload_retry": overload_retried,
        }
    return result

# --------------------------------------------------------------- ledger ---

LEDGER_HEADER = "# WorkBuddy 执行台账\n\n由桥自动追加，双方只读，勿手工编辑。\n"


def append_ledger(task_args, repo_path, requested_model, result, report_path=None):
    """Append one execution record to LEDGER.md. Append-only via O_APPEND
    (atomic per write on POSIX for lines of this size)."""
    ts = time.strftime("%Y-%m-%dT%H:%M:%S")
    attempts = result.get("attempts") or []
    final_model = attempts[-1]["model"] if attempts else (requested_model or load_config().get("default_model"))
    recovery = ""
    rec = result.get("recovery")
    if rec:
        bits = []
        if rec.get("model_fallback"):
            bits.append("链式回退:" + "→".join(a["model"] for a in attempts))
        if rec.get("network_retries"):
            bits.append("网络重试x%d" % rec["network_retries"])
        if rec.get("overload_retry"):
            bits.append("过载重试")
        recovery = "（恢复: %s）" % "，".join(bits) if bits else ""
    resumed = result.get("resumed_session")
    status = result.get("status", "unknown")
    duration = result.get("duration_seconds")
    session = result.get("session_id") or "-"
    instruction = (task_args.get("instruction") or "").strip().replace("\n", " ")
    if len(instruction) > 200:
        instruction = instruction[:200] + "…"
    body = (result.get("result") or result.get("message") or "").strip()
    if len(body) > 800:
        body = body[:800] + "\n…（摘要截断）"

    entry = (
        "\n## [%s] %s @ %s\n"
        "- 模型: %s %s\n"
        "- 状态: %s ｜ 耗时 %ss ｜ session: %s%s\n"
        "- 指令: %s\n"
        "- 结果摘要:\n%s\n"
    ) % (ts, task_args.get("type", "general"), repo_path,
         final_model, recovery, status, duration, session,
         (" ｜ 续用会话" if resumed else ""),
         instruction or "(空)", body or "(无输出)")
    if report_path:
        entry += "- 完整报告: %s\n" % report_path
    try:
        if not os.path.exists(LEDGER_PATH):
            with open(LEDGER_PATH, "a", encoding="utf-8") as f:
                f.write(LEDGER_HEADER)
        fd = os.open(LEDGER_PATH, os.O_WRONLY | os.O_APPEND)
        try:
            os.write(fd, entry.encode("utf-8"))
        finally:
            os.close(fd)
    except Exception:
        pass  # ledger is best-effort; never break the task return path


def read_ledger(last_n=5):
    """Return the last `last_n` ledger entries as raw markdown chunks."""
    try:
        with open(LEDGER_PATH, "r", encoding="utf-8") as f:
            content = f.read()
    except FileNotFoundError:
        return {"entries": [], "note": "台账为空（尚无执行记录）"}
    except Exception as e:
        return {"entries": [], "note": "读取失败: %s" % e}
    entries = re.findall(r"(?ms)^## \[.*?(?=^## \[|\Z)", content)
    entries = [e.strip() for e in entries if e.strip()]
    try:
        last_n = max(1, min(int(last_n), 50))
    except Exception:
        last_n = 5
    return {"total_entries": len(entries), "entries": entries[-last_n:]}

# ------------------------------------------------------------- MCP layer ---

TOOLS = [
    {
        "name": "workbuddy_run_task",
        "description": (
            "Delegate a task to WorkBuddy Code CLI (Tencent's coding agent), which runs "
            "headless in the given repo directory and returns its final report. Use type "
            "'write_code' to implement/modify code, 'review_code' for a code review report, "
            "'general' for other local tasks. Runs synchronously (may take minutes); failures "
            "are auto-recovered (rate limit -> fallback model chain, network -> retry, "
            "overload -> delayed retry)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "type": {
                    "type": "string",
                    "enum": ["write_code", "review_code", "general"],
                },
                "repo_path": {
                    "type": "string",
                    "description": "Absolute path of the project directory the CLI runs in.",
                },
                "instruction": {
                    "type": "string",
                    "description": "Self-contained task description (the CLI cannot see this conversation).",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": "Max execution time in seconds (default 480, max 540).",
                },
                "model": {
                    "type": "string",
                    "description": (
                        "Executor model; nicknames/aliases are auto-resolved (ds, dsv41flash, "
                        "deepseek-flash, glm, kimi, gpt, 谷歌, 混元, auto, ...). Omit or 'auto' "
                        "to use the configured default model."
                    ),
                },
                "resume_session": {
                    "type": "string",
                    "description": (
                        "Session ID returned by a previous run_task in the SAME repo. Resuming "
                        "keeps the executor's project understanding, saving significant time and "
                        "tokens on multi-step plans. Omit for a fresh session."
                    ),
                },
                "detail": {
                    "type": "string",
                    "enum": ["auto", "brief", "full"],
                    "description": (
                        "Result verbosity returned to you. 'auto' (default): brief summary for "
                        "write_code/general, full report for review_code. 'brief' always; 'full' "
                        "always. The full report is ALWAYS saved to full_report_path either way — "
                        "read that file only when you truly need details."
                    ),
                },
            },
            "required": ["type", "repo_path", "instruction"],
        },
    },
    {
        "name": "workbuddy_set_models",
        "description": (
            "Switch the bridge's default executor model and/or the rate-limit fallback "
            "chain. Accepts the same aliases as run_task (ds, glm, kimi, auto, ...). "
            "Settings persist in config.json and take effect immediately."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "default_model": {
                    "type": "string",
                    "description": "New default executor model (alias or official ID). Omit to keep current.",
                },
                "fallback_models": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "New ordered fallback chain for rate limits. Omit to keep current.",
                },
            },
        },
    },
    {
        "name": "workbuddy_get_models",
        "description": "Show current default model, fallback chain, and recent rate-limit memory.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "workbuddy_read_ledger",
        "description": (
            "Read the shared execution ledger (LEDGER.md) that the bridge appends to after "
            "every delegated run: timestamp, task type, repo, model used, status, and result "
            "summary. Use it to recall what WorkBuddy did previously — e.g. when starting a "
            "new session, resuming a multi-step plan, or verifying past changes. Returns the "
            "most recent entries (default 5, max 50)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "last_n": {
                    "type": "integer",
                    "description": "How many most-recent entries to return (default 5, max 50).",
                },
            },
        },
    },
]


def tool_set_models(args):
    cfg = load_config()
    changed = []
    if args.get("default_model") is not None:
        resolved = resolve_model(args["default_model"])
        if resolved is None:
            raise ValueError("default_model 不能设为 auto/default")
        cfg["default_model"] = resolved
        changed.append("default_model=%s" % resolved)
    if args.get("fallback_models") is not None:
        chain = []
        for m in args["fallback_models"]:
            r = resolve_model(m)
            if r and r not in chain:
                chain.append(r)
        if not chain:
            raise ValueError("fallback_models 不能为空——清空回退链会让限流时无路可退")
        cfg["fallback_models"] = chain
        changed.append("fallback_models=%s" % chain)
    if changed:
        save_config(cfg)
    return {"status": "ok", "changed": changed, "config": cfg}


def tool_get_models():
    cfg = load_config()
    ttl = float(cfg.get("rate_limit_memory_minutes", 10)) * 60
    now = time.monotonic()
    limited = [m for m, t in RATE_LIMIT_MEMORY.items() if now - t < ttl]
    return {"config": cfg, "recently_rate_limited": limited}


def handle_call(name, args):
    if name == "workbuddy_run_task":
        repo_path = args["repo_path"]
        if not repo_path.startswith("/"):
            raise ValueError("repo_path must be an absolute path")
        if not os.path.isdir(repo_path):
            # pre-validate: otherwise a bad cwd surfaces later as a misleading
            # "CLI not found" FileNotFoundError from subprocess
            raise ValueError("repo_path 不存在或不是目录: %s" % repo_path)
        instruction = (args.get("instruction") or "").strip()
        if not instruction:
            raise ValueError("instruction 不能为空")
        timeout = min(int(args.get("timeout_seconds", 480)), 540)
        prompt = compose_prompt(args["type"], instruction)
        model = resolve_model(args.get("model"))
        resume = args.get("resume_session")
        detail = args.get("detail") or "auto"
        result = run_codebuddy(prompt, repo_path, timeout, model=model, resume=resume)
        if resumed := (resume and result.get("session_id")):
            result["resumed_session"] = True
        # session chaining: always surface it so the planner can pass it back
        if result.get("session_id"):
            result["resume_session"] = result["session_id"]
        # detail economy: brief by default except review reports, which are the deliverable
        full_text = result.get("result") or result.get("message") or ""
        effective = detail if detail in ("brief", "full") else ("full" if args["type"] == "review_code" else "brief")
        report_path = save_report(full_text, args["type"])
        if effective == "brief" and result.get("status") == "done":
            result["result"] = make_brief(full_text)
            result["detail"] = "brief"
        result["detail"] = effective
        if report_path:
            result["full_report_path"] = report_path
        append_ledger(args, repo_path, model, result, report_path=report_path)
        return result
    if name == "workbuddy_set_models":
        return tool_set_models(args)
    if name == "workbuddy_get_models":
        return tool_get_models()
    if name == "workbuddy_read_ledger":
        return read_ledger(args.get("last_n", 5))
    raise ValueError("Unknown tool: %s" % name)


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        method = msg.get("method")
        req_id = msg.get("id")
        if req_id is None:
            continue  # notification
        if method == "initialize":
            params = msg.get("params") or {}
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "workbuddy-bridge", "version": "2.4.0"},
                },
            }
        elif method == "tools/list":
            resp = {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
        elif method == "tools/call":
            params = msg.get("params") or {}
            try:
                result = handle_call(params.get("name"), params.get("args") or {})
                resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]},
                }
            except Exception as e:
                resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": "ERROR: %s" % e}], "isError": True},
                }
        elif method == "ping":
            resp = {"jsonrpc": "2.0", "id": req_id, "result": {}}
        else:
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": "Method not found: %s" % method},
            }
        try:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
        except BrokenPipeError:
            return  # client closed the stream; nothing left to serve


if __name__ == "__main__":
    main()
