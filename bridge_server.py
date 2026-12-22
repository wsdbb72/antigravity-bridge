#!/usr/bin/env python3
"""
WorkBuddy Bridge (CLI mode) - MCP stdio server for Google Antigravity.

Delegates coding tasks from Antigravity to a local coding CLI executor in
headless mode. Tasks run synchronously by default (background=true detaches
them into a long-lived worker process). Two executors are supported,
switchable per call or via config:
- codebuddy: WorkBuddy Code CLI (Tencent official model channel)
- opencode:  OpenCode CLI (Anthropic / OpenAI / Google / ... with the user's
  own `opencode auth login` credentials)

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

import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

PROTOCOL_VERSION = "2024-11-05"
SERVER_VERSION = "2.9.5"
CODEBUDDY_BIN = "codebuddy"
# GUI launchers (Antigravity) do not source ~/.zshrc, so the install dirs may
# be absent from PATH: fall back to the well-known install locations.
CODEBUDDY_FALLBACK_BINS = (
    os.path.expanduser("~/.local/bin/codebuddy"),
    os.path.expanduser("~/.opencode/bin/codebuddy"),
)
OPENCODE_BIN = "opencode"
OPENCODE_FALLBACK_BIN = os.path.expanduser("~/.opencode/bin/opencode")
PCL_BIN = "pcl"
PCL_FALLBACK_BINS = (
    os.path.expanduser("~/.local/bin/pcl"),
    os.path.expanduser("~/.local/share/node/bin/pcl"),
)
BRIDGE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BRIDGE_DIR, "config.json")
LEDGER_PATH = os.path.join(BRIDGE_DIR, "LEDGER.md")
JOBS_DIR = os.path.join(BRIDGE_DIR, "jobs")
RATE_LIMITS_PATH = os.path.join(BRIDGE_DIR, "rate_limits.json")

DEFAULT_CONFIG = {
    "executor": "codebuddy",  # which CLI runs the task: codebuddy | opencode
    "default_model": "deepseek-v4.1-flash",
    "fallback_models": ["glm-5.3-flash", "kimi-k3"],
    # opencode has its own model namespace (provider/model); per-executor defaults
    "opencode_default_model": "opencode/deepseek-v4.1-flash-free",
    "opencode_fallback_models": [
        "phanthy_launcher_compatible/deepseek-v4.1-flash-1214",
        "opencode-go/deepseek-v4.1-flash",
        "phanthy_launcher_compatible/glm-5.3-flash",
        "opencode-go/glm-5.3-flash",
    ],
    # opencode task-slot routing: code = write_code/review_code, general = the rest,
    # free = zero-cost models reachable via model="free"
    "opencode_model_slots": {},
    # pre-classify with the free slot before slot routing (guards against a
    # miscategorized task from the planner); disable to route by declared type
    "opencode_auto_classify": True,
    "opencode_classify_timeout_seconds": 60,
    # when free is available, prefer it over paid ds4.1 even if ds4.1 was
    # requested/routed explicitly (falls back to ds4.1 immediately on 429)
    "opencode_prefer_free_when_available": True,
    "network_retries": 2,
    "network_backoff_seconds": [3, 8],
    "overload_retry_delay_seconds": 5,
    "rate_limit_memory_minutes": 10,
    # background=true tasks run detached from the MCP call; this is their
    # wall-clock cap (RAID5/HDD servers with many small files can take hours)
    "background_max_seconds": 21600,
    # brief summary cap (chars) returned to the planner; full report stays on disk
    "brief_max_chars": 400,
}

RATE_LIMIT_HARD_SIGNS = ("rate limit", "rate-limit", "ratelimit", "429",
                         "quota", "too many requests", "超出频率限制",
                         "使用量已超出", "额度")
RATE_LIMIT_SOFT_SIGNS = ("overloaded", "overload", "server busy", "繁忙",
                         "过载", "高负载", " capacity")
MODEL_REJECTED_SIGNS = (
    "trainingnotallowed", "allow paid endpoints that train",
    "trains on request data",
    "model not found", "model_not_found", "model unavailable",
    "model is not available", "unknown model",
    "invalid model reference", "pcl cli not found",
    "phanthy_launcher", "phanthy launcher", "phanthy",
    "not logged in to phanthy", "phanthy 未登录", "未登录",
    "insufficient balance", "insufficient credit", "insufficient quota",
    "积分不足", "余额不足", "402 payment required", "payment required",
    "402", "missing_or_expired_plan", "免费用户不支持使用 cli",
    "请升级到付费套餐", "provider.quota",
)
NETWORK_SIGNS = ("connection refused", "connection reset", "connection closed",
                 "econnrefused", "econnreset", "econnaborted", "epipe",
                 "enotfound", "getaddrinfo", "dns", "network unreachable",
                 "socket hang up", "fetch failed", "etimedout", "timed out",
                 "tls handshake", "ssl", "unreachable", "offline",
                 "网络连接", "网络错误", "网络异常", "检查网络", "连接失败",
                 "连接超时", "断网")

_STATE_LOCK = threading.RLock()

# e.g. "将在 2026-12-20 20:29:25 UTC+8 重置"; supports UTC / UTC+08 / UTC-5 /
# UTC+8:00 as well as bare +08:00 / Z offsets.
_RATE_LIMIT_RESET_RE = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})"
    r"(?:\.\d+)?\s*"
    r"(?:(?:UTC|GMT)(?:\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?)?|([+-])(\d{2}):?(\d{2})|Z)"
)
# OpenCode 429 payload relative cooldown fields:
#   "retryAfterMs": 30500 / retry_after_ms: 30500  (milliseconds)
#   "retryAfter": 30 / retry_after: 30 / Retry-After: 30 (seconds)
_RETRY_AFTER_MS_RE = re.compile(
    r"""(?i)(?:"retry[-_]?after[-_]?ms"|'retry[-_]?after[-_]?ms'"""
    r"""|\bretry[-_]?after[-_]?ms\b)\s*[:=]\s*["']?(\d+(?:\.\d+)?)"""
)
_RETRY_AFTER_RE = re.compile(
    r"""(?i)(?:"retry[-_]?after"|'retry[-_]?after'"""
    r"""|\bretry[-_]?after\b)\s*[:=]\s*["']?(\d+(?:\.\d+)?)"""
)
_RETRY_AFTER_MIN_SECONDS = 5.0
_RETRY_AFTER_MAX_SECONDS = 86400.0


def parse_rate_limit_reset(text):
    """Extract the 429 reset time from CLI error text and return Unix epoch
    seconds (float), or None when absent/unparseable. Supports absolute reset
    timestamps and relative cooldown fields (retryAfterMs / retryAfter /
    retry_after / Retry-After) clamped to 5s..86400s. The returned timestamp
    may already be in the past; callers decide the fallback policy."""
    if not text:
        return None
    raw = str(text)
    for m in _RATE_LIMIT_RESET_RE.finditer(raw):
        year, month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 7))
        sign = m.group(7) or m.group(10)
        off_h = m.group(8) or m.group(11) or 0
        off_m = m.group(9) or m.group(12) or 0
        off_h, off_m = int(off_h), int(off_m)
        if off_h > 23 or off_m > 59:
            continue
        delta = timedelta(hours=off_h, minutes=off_m)
        tz = timezone(delta if sign != "-" else -delta)
        try:
            return datetime(year, month, day, hour, minute, second, tzinfo=tz).timestamp()
        except ValueError:
            continue
    m = _RETRY_AFTER_MS_RE.search(raw)
    if m:
        try:
            seconds = float(m.group(1)) / 1000.0
        except (TypeError, ValueError):
            seconds = None
        if seconds is not None:
            seconds = max(_RETRY_AFTER_MIN_SECONDS,
                          min(_RETRY_AFTER_MAX_SECONDS, seconds))
            return time.time() + seconds
    m = _RETRY_AFTER_RE.search(raw)
    if m:
        try:
            seconds = float(m.group(1))
        except (TypeError, ValueError):
            seconds = None
        if seconds is not None:
            seconds = max(_RETRY_AFTER_MIN_SECONDS,
                          min(_RETRY_AFTER_MAX_SECONDS, seconds))
            return time.time() + seconds
    return None


def _load_rate_limits(now=None):
    """Reload shared rate-limit expiry memory from RATE_LIMITS_PATH (best
    effort). Expired entries are dropped on read; the in-memory dict mirrors
    the file so MCP main and detached background workers share exact deadlines."""
    now = time.time() if now is None else now
    with _STATE_LOCK:
        raw = None
        try:
            with open(RATE_LIMITS_PATH, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except FileNotFoundError:
            raw = None
        except Exception:
            raw = None
        if isinstance(raw, dict):
            cleaned = {}
            changed = False
            for k, v in raw.items():
                try:
                    exp = float(v)
                except (TypeError, ValueError):
                    changed = True
                    continue
                if not isinstance(k, str) or exp <= now:
                    changed = True
                    continue
                cleaned[k] = exp
            if len(cleaned) != len(raw):
                changed = True
            dict.clear(RATE_LIMIT_MEMORY)
            dict.update(RATE_LIMIT_MEMORY, cleaned)
            if changed:
                _save_rate_limits(cleaned)
        else:
            for m in [m for m, exp in list(RATE_LIMIT_MEMORY.items())
                      if not isinstance(exp, (int, float)) or exp <= now]:
                dict.pop(RATE_LIMIT_MEMORY, m, None)
        return dict(RATE_LIMIT_MEMORY)


def _save_rate_limits(entries=None):
    """Atomically persist rate-limit expiries (temp file + os.replace) under
    _STATE_LOCK. Best effort: IO errors never break the task."""
    tmp = None
    try:
        with _STATE_LOCK:
            data = dict(RATE_LIMIT_MEMORY if entries is None else entries)
            payload = {}
            for k, v in data.items():
                try:
                    payload[str(k)] = float(v)
                except (TypeError, ValueError):
                    continue
            path = RATE_LIMITS_PATH
            parent = os.path.dirname(path) or "."
            os.makedirs(parent, exist_ok=True)
            tmp = "%s.tmp.%d.%d.%d" % (
                path, os.getpid(), threading.get_ident(), time.time_ns())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            os.replace(tmp, path)
            tmp = None
    except Exception:
        if tmp:
            try:
                os.remove(tmp)
            except Exception:
                pass


class _RateLimitMemory(dict):
    """In-memory expiry map (model key -> Unix epoch). Direct mutations by
    tests/callers persist to the shared file so memory and file stay in sync."""

    def _persist(self):
        _save_rate_limits(self)

    def clear(self):
        with _STATE_LOCK:
            dict.clear(self)
            self._persist()

    def __setitem__(self, key, value):
        with _STATE_LOCK:
            dict.__setitem__(self, key, value)
            self._persist()

    def __delitem__(self, key):
        with _STATE_LOCK:
            dict.__delitem__(self, key)
            self._persist()

    def pop(self, key, *default):
        with _STATE_LOCK:
            result = dict.pop(self, key, *default)
            self._persist()
            return result

    def update(self, *args, **kwargs):
        with _STATE_LOCK:
            dict.update(self, *args, **kwargs)
            self._persist()


RATE_LIMIT_MEMORY = _RateLimitMemory()  # model_id -> Unix epoch seconds when the rate limit expires


def _remember_rate_limit(rl_key, result, ttl_seconds):
    """Store the rate-limit expiry for `rl_key`: use the reset time parsed
    from the error text when it is in the future, otherwise fall back to TTL."""
    if not rl_key:
        return
    now = time.time()
    text = " ".join(str(result.get(k) or "") for k in ("message", "result"))
    reset_at = parse_rate_limit_reset(text)
    with _STATE_LOCK:
        if reset_at is not None and reset_at > now:
            RATE_LIMIT_MEMORY[rl_key] = reset_at
        else:
            RATE_LIMIT_MEMORY[rl_key] = now + ttl_seconds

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
    try:
        brief_max = int(cfg.get("brief_max_chars", DEFAULT_CONFIG["brief_max_chars"]))
    except (TypeError, ValueError):
        brief_max = DEFAULT_CONFIG["brief_max_chars"]
    cfg["brief_max_chars"] = max(100, min(4000, brief_max))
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

# -------------------------------------------------- opencode model lookup ---

OPENCODE_PROVIDER_ALIASES = {
    "claude": "anthropic", "anthropic": "anthropic", "anthropicclaude": "anthropic",
    "gpt": "openai", "openai": "openai", "chatgpt": "openai",
    "gemini": "google", "google": "google",
    "deepseek": "deepseek", "深度求索": "deepseek",
    "kimi": "moonshotai", "moonshot": "moonshotai", "月之暗面": "moonshotai",
    "glm": "zhipuai", "zhipu": "zhipuai", "chatglm": "zhipuai", "智谱": "zhipuai",
    "qwen": "alibaba", "通义": "alibaba",
    "grok": "xai", "xai": "xai",
    "mistral": "mistral",
    "local": "ollama", "ollama": "ollama",
}

_OPENCODE_MODELS_CACHE = {"ts": 0.0, "models": []}


def _codebuddy_bin():
    """Locate the codebuddy CLI even when launched from a GUI app whose PATH
    lacks ~/.local/bin (mirrors _opencode_bin)."""
    found = shutil.which(CODEBUDDY_BIN)
    if found:
        return found
    for cand in CODEBUDDY_FALLBACK_BINS:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _opencode_bin():
    found = shutil.which(OPENCODE_BIN)
    if found:
        return found
    if os.path.isfile(OPENCODE_FALLBACK_BIN):
        return OPENCODE_FALLBACK_BIN
    return None


def _pcl_bin():
    """Locate the Phanthy Code Launcher CLI (`pcl`), including install dirs
    absent from a GUI app's PATH (mirrors _opencode_bin)."""
    found = shutil.which(PCL_BIN)
    if found:
        return found
    for cand in PCL_FALLBACK_BINS:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _normalize_phanthy_model(model):
    """Normalize `pcl:<name>` shorthand to the Phanthy provider/model id.
    Full `phanthy_launcher_*` ids and other model strings pass through."""
    if not isinstance(model, str):
        return model
    m = model.strip()
    if m.lower().startswith("pcl:"):
        name = m[4:].strip()
        if not name:
            return m
        if name.lower().startswith("phanthy_launcher_"):
            return name
        return "phanthy_launcher_compatible/" + name
    return m


def _is_phanthy_model(model):
    """True for Phanthy model ids (`phanthy_launcher_*`) and `pcl:<name>`."""
    if not isinstance(model, str):
        return False
    m = model.strip()
    if m.lower().startswith("pcl:"):
        return bool(m[4:].strip())
    return m.lower().startswith("phanthy_launcher_")


def _opencode_models():
    """Live list of available opencode models (provider/model ids), cached 5 min.
    `opencode models` prints one provider/model id per line (no --format json
    support on this subcommand)."""
    with _STATE_LOCK:
        if time.time() - _OPENCODE_MODELS_CACHE["ts"] < 300:
            return list(_OPENCODE_MODELS_CACHE["models"])
    bin_path = _opencode_bin()
    if not bin_path:
        return []
    try:
        proc = subprocess.run(
            [bin_path, "models"],
            capture_output=True, text=True, timeout=30,
            stdin=subprocess.DEVNULL,  # same reason as _run_once: never touch the MCP stream
        )
        raw = (proc.stdout or "").strip()
        if not raw:
            return []
        try:  # tolerate a future --format json capability
            data = json.loads(raw)
        except Exception:
            data = raw.splitlines()
        models = []
        for item in data if isinstance(data, list) else []:
            if isinstance(item, str) and item.strip():
                line = item.strip()
                # keep only model-id-looking lines, skip help/table decoration
                if "/" in line and " " not in line:
                    models.append(line)
            elif isinstance(item, dict):
                mid = item.get("id") or item.get("model") or item.get("name")
                if isinstance(mid, str) and mid:
                    models.append(mid)
        if models:
            with _STATE_LOCK:
                _OPENCODE_MODELS_CACHE.update(ts=time.time(), models=models)
        return models
    except Exception:
        return []


OPENCODE_FREE_ALIASES = ("free", "freemodel", "免费", "零成本", "零成本槽", "免费槽")
OPENCODE_SLOT_KEYS = ("code", "general", "free")


def resolve_opencode_model(model):
    """Resolve a nickname to opencode's provider/model id.
    Strategy (in order):
      1. provider/model strings pass through untouched
      2. codebuddy alias table (ds, glm53flash, kimi, ...) resolves to a
         canonical model ID, tail-matched against the live list — the
         opencode-go gateway hosts the same model names as the codebuddy
         channel (opencode-go/deepseek-v4.1-flash, ...)
      3. provider aliases (claude -> anthropic/..., gpt -> openai/...)
      4. free-slot aliases (model="free" -> the configured zero-cost slot)
      5. fuzzy single match on the live list; otherwise passthrough"""
    if not model:
        return None
    m = model.strip()
    if _is_phanthy_model(m):
        return _normalize_phanthy_model(m)
    if "/" in m:
        return m
    n = m.translate(_NORM_TRANS).lower()
    if n in OPENCODE_FREE_ALIASES:
        return (load_config().get("opencode_model_slots") or {}).get("free") or m
    models = _opencode_models()
    if "contributor" not in m.lower():
        # contributor models require a training-authorization account
        models = [x for x in models if "contributor" not in x.lower()]
    canonical = resolve_model(m)
    if canonical:
        tail_matches = [x for x in models if x.split("/", 1)[1] == canonical]
        if tail_matches:
            return tail_matches[0]
        exact = [x for x in models if x == canonical]
        if exact:
            return exact[0]
    n = m.translate(_NORM_TRANS).lower()
    provider = OPENCODE_PROVIDER_ALIASES.get(n)
    if provider:
        matches = [x for x in models if x.split("/", 1)[0].lower() == provider]
        if matches:
            return matches[0]
        return "%s/%s" % (provider, m)  # best effort when the live list is empty
    cands = [x for x in models if n in x.translate(_NORM_TRANS).lower()]
    if len(cands) == 1:
        return cands[0]
    return m

# ------------------------------------------------------------- prompting ---

TYPE_PROMPTS = {
    "write_code": (
        "在当前项目目录中完成以下编码任务：\n{instruction}\n\n"
        "要求：动手实现（可直接读写文件、执行命令）；改动前先理解项目结构与相关代码；"
        "完成后自行验证（如有测试/构建命令则运行）。\n"
        "若涉及大规模文件枚举/搜索（海量小文件、RAID 机械盘、远程挂载），"
        "写脚本让结果落盘到文件再读取摘要，不要在会话里逐个处理文件。\n"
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
        "{instruction}\n\n"
        "注意：若涉及大规模文件枚举/搜索（海量小文件、RAID 机械盘、远程挂载），"
        "用 find/rsync --dry-run/du 等命令把结果写入文件，再读取文件摘要分析，"
        "不要在会话里逐个处理文件。\n"
        "完成后用中文摘要：第一行一句话结论，然后要点逐条列出，"
        "全文不超过 20 行，不要粘贴大段输出。"
    ),
}


def compose_prompt(task_type, instruction):
    tpl = TYPE_PROMPTS.get(task_type)
    if tpl is None:
        raise ValueError("type must be one of: write_code, review_code, general")
    return tpl.format(instruction=instruction)

REPORTS_DIR = os.path.join(BRIDGE_DIR, "reports")

BRIEF_MAX_CHARS = 400
BRIEF_MAX_LINES = 12


def _brief_limit():
    try:
        limit = int(load_config().get("brief_max_chars", BRIEF_MAX_CHARS))
    except (TypeError, ValueError):
        limit = BRIEF_MAX_CHARS
    return max(100, min(4000, limit))


def make_brief(text, max_chars=None):
    """Compact summary for the planning model: first lines only, capped by
    brief_max_chars (default 400, range 100~4000)."""
    limit = _brief_limit() if max_chars is None else max(100, min(4000, int(max_chars)))
    text = (text or "").strip()
    lines = text.splitlines()
    brief_lines = []
    used = 0
    for ln in lines[:BRIEF_MAX_LINES]:
        brief_lines.append(ln)
        used += len(ln) + 1
        if used >= limit:
            break
    brief = "\n".join(brief_lines)
    truncated = len(brief) < len(text)
    if len(brief) > limit:
        truncated = True
    if truncated:
        hint = "\n…（已精简，完整报告见 full_report_path）"
        if len(brief) + len(hint) > limit:
            brief = brief[:max(limit - len(hint), 0)]
        brief += hint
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


def _collect_json_values(obj, keys, acc):
    """Recursively collect non-empty string values for the given keys."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys and isinstance(v, str) and v.strip():
                acc.append(v.strip())
            else:
                _collect_json_values(v, keys, acc)
    elif isinstance(obj, list):
        for v in obj:
            _collect_json_values(v, keys, acc)


def _parse_output(out, err, returncode, executor="codebuddy", lenient=False):
    """Parse CLI output (opencode NDJSON / codebuddy JSON / plain text).
    Returns (result_text, is_error, session_id). When lenient=True (timeout
    path), malformed/truncated lines are skipped and text/session ids are
    recovered from a partially received event stream."""
    out = (out or "").strip()
    err = (err or "").strip()

    # 1) NDJSON event stream (opencode --format json): every line is JSON
    ndjson = None
    if out.lstrip().startswith("{"):
        events, ok = [], True
        for ln in out.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                events.append(json.loads(ln))
            except Exception:
                if lenient:
                    continue
                ok = False
                break
        if ok and events:
            ndjson = events

    parsed = None
    if ndjson is None:
        try:
            parsed = json.loads(out)
        except Exception:
            pass

    sid_keys = ("sessionID", "session_id", "sessionId")
    if ndjson is not None:
        # Defensive extraction: opencode's NDJSON events nest payloads (e.g.
        # {"type":"text","part":{"text":...}}), so scan recursively for
        # session ids and text values anywhere in the event stream.
        session_id = None
        texts = []
        sid_acc = []
        _collect_json_values(ndjson, sid_keys, sid_acc)
        if sid_acc:
            session_id = sid_acc[0]
        _collect_json_values(ndjson, ("text",), texts)
        result_text = "\n".join(texts) if texts else (out or err or "(no output)")
        is_error = returncode != 0
    elif isinstance(parsed, list):
        # codebuddy --output-format json emits an event stream array;
        # extract only the final "result" event.
        result_text, is_error, session_id = None, returncode != 0, None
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
        is_error = returncode != 0
        session_id = None

    if lenient:
        # Recover a session id from truncated JSON/NDJSON even if it did not
        # parse as a complete document.
        if not session_id:
            m = re.search(r'"(?:sessionID|session_id|sessionId)"\s*:\s*"([^"]+)"', out)
            if m:
                session_id = m.group(1)
        # Recover text payloads from a truncated codebuddy/opencode JSON blob.
        if result_text == (out or err or "(no output)") and out.lstrip()[:1] in ("{", "["):
            texts = []
            for key in ("text", "result"):
                for m in re.finditer(r'"%s"\s*:\s*("(?:[^"\\]|\\.)*")' % key, out):
                    try:
                        val = json.loads(m.group(1))
                    except Exception:
                        continue
                    if isinstance(val, str) and val.strip():
                        texts.append(val.strip())
                if texts:
                    break
            if texts:
                result_text = "\n".join(texts)
    return result_text, is_error, session_id


_ACTIVE_CLI_PROCS = set()
_ACTIVE_CLI_LOCK = threading.Lock()
_CURRENT_JOB_ID = None
_REQUEST_LOCAL = threading.local()
_INFLIGHT_REQS = {}  # req_id -> {"cancel_event": Event, "procs": set}
_INFLIGHT_LOCK = threading.Lock()
_STDOUT_LOCK = threading.Lock()


def _current_request_ctx():
    return getattr(_REQUEST_LOCAL, "ctx", None)


def _is_request_cancelled():
    ctx = _current_request_ctx()
    return bool(ctx and ctx["cancel_event"].is_set())


def _cancel_request(req_id):
    """Mark an in-flight JSON-RPC request as cancelled and kill its CLI trees."""
    with _INFLIGHT_LOCK:
        ctx = _INFLIGHT_REQS.get(req_id)
        if not ctx:
            return False
        ctx["cancel_event"].set()
        procs = list(ctx["procs"])
    for p in procs:
        _kill_process_tree(p)
    return True


def _cancel_all_inflight():
    with _INFLIGHT_LOCK:
        items = list(_INFLIGHT_REQS.values())
        procs = []
        for ctx in items:
            ctx["cancel_event"].set()
            procs.extend(ctx["procs"])
    for p in procs:
        _kill_process_tree(p)


def _register_cli_proc(proc):
    with _ACTIVE_CLI_LOCK:
        _ACTIVE_CLI_PROCS.add(proc)
    ctx = _current_request_ctx()
    if ctx is not None:
        killed = False
        with _INFLIGHT_LOCK:
            ctx["procs"].add(proc)
            if ctx["cancel_event"].is_set():
                killed = True
        if killed:
            _kill_process_tree(proc)


def _unregister_cli_proc(proc):
    with _ACTIVE_CLI_LOCK:
        _ACTIVE_CLI_PROCS.discard(proc)
    ctx = _current_request_ctx()
    if ctx is not None:
        with _INFLIGHT_LOCK:
            ctx["procs"].discard(proc)


def _kill_active_cli_processes():
    with _ACTIVE_CLI_LOCK:
        procs = list(_ACTIVE_CLI_PROCS)
    for p in procs:
        _kill_process_tree(p)


def _record_job_cli_pgid(pgid):
    job_id = _CURRENT_JOB_ID
    if not job_id:
        return
    try:
        def _upd(cur):
            if not cur or cur.get("status") != "running":
                return None
            cur["cli_pgid"] = pgid
            return cur
        _update_job(job_id, _upd)
    except Exception:
        pass


def _kill_process_tree(proc):
    # kill the whole process group: the CLI spawns grandchildren that a
    # plain proc.kill() would leave behind, still burning CPU/tokens
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _timeout_result(timeout, started, proc, out, err, executor):
    """Build the timeout result, preserving any partially received output and
    session id so the planner can resume / inspect progress."""
    try:
        proc_returncode = getattr(proc, "returncode", None)
    except Exception:
        proc_returncode = None
    partial_text, _, session_id = _parse_output(
        out, err, proc_returncode if proc_returncode is not None else -1,
        executor=executor, lenient=True)
    partial_text = (partial_text or "").strip()
    if partial_text == "(no output)":
        partial_text = ""
    # Cap what goes back into the planner's context: a chatty CLI can emit
    # hundreds of KB before the timeout. The full report is not preserved
    # beyond this cap (timeout progress output is diagnostic, not deliverable).
    if len(partial_text) > 4000:
        partial_text = partial_text[:4000] + "\n…（部分输出已截断）"
    message = (
        "Task did not finish within %ds. The CLI process tree was terminated. "
        "Split the task into smaller steps, increase timeout_seconds (sync cap 1800), "
        "or re-run with background=true (cap background_max_seconds, default 6h) "
        "and poll with workbuddy_poll_jobs." % timeout
    )
    if partial_text:
        result_text = (
            message + "\n\n[超时前已捕获的部分输出]\n" + partial_text
        )
    else:
        result_text = message + "\n\n[超时前没有捕获到任何部分输出]"
    return {
        "status": "timeout",
        "duration_seconds": round(time.time() - started),
        "message": message,
        "session_id": session_id,
        "result": result_text,
        "partial_output": partial_text,
    }


def _run_once(prompt, repo_path, timeout, model, resume=None, executor="codebuddy",
              on_progress=None):
    started = time.time()
    if _is_request_cancelled():
        return {
            "status": "cancelled",
            "duration_seconds": 0,
            "message": "Request cancelled by MCP client.",
        }
    popen_env = None
    phanthy_model = executor == "opencode" and _is_phanthy_model(model)
    if executor == "opencode":
        if phanthy_model:
            pcl_path = _pcl_bin()
            if not pcl_path:
                return {
                    "status": "error",
                    "message": "pcl CLI not found. Install Phanthy Code Launcher and ensure `pcl` is on PATH.",
                }
            model = _normalize_phanthy_model(model)
            # pcl opencode ... launches opencode as a child: make sure the
            # usual per-user bin dirs are at the front of PATH.
            # --standalone: do not attach to the machine-wide `opencode serve
            # --service` daemon, which inherits neither the local proxy ports
            # nor OPENCODE_CONFIG_CONTENT injected by pcl (causes ECONNREFUSED).
            cmd = [pcl_path, "opencode", "run", "--standalone", "--auto",
                   "--archived", "--format", "json"]
            popen_env = os.environ.copy()
            extra = [os.path.expanduser("~/.opencode/bin"),
                     os.path.expanduser("~/.local/bin")]
            rest = [p for p in (popen_env.get("PATH") or "").split(os.pathsep)
                    if p and p not in extra]
            popen_env["PATH"] = os.pathsep.join(extra + rest)
        else:
            bin_path = _opencode_bin()
            if not bin_path:
                return {
                    "status": "error",
                    "message": "opencode CLI not found. Install: curl -fsSL https://opencode.ai/install | bash",
                }
            # --auto: approve permissions (headless); --archived: keep scripted
            # runs out of the interactive session list; --format json: NDJSON events
            cmd = [bin_path, "run", "--auto", "--archived", "--format", "json"]
        if model:
            cmd += ["--model", model]
        if resume:
            cmd += ["--session", resume]
        cmd.append(prompt)
    else:
        cb_path = _codebuddy_bin()
        if not cb_path:
            return {
                "status": "error",
                "message": "codebuddy CLI not found on PATH. Install: npm install -g @tencent-ai/codebuddy-code",
            }
        cmd = [cb_path, "-p", prompt, "-y", "--output-format", "json"]
        if model:
            cmd += ["--model", model]
        if resume:
            cmd += ["-r", resume]
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=repo_path,
            stdin=subprocess.DEVNULL,  # never inherit the MCP stream: CLI CLIs
            # (opencode run) may block on the inherited stdin waiting for EOF
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=popen_env,
            text=True,
            start_new_session=True,  # own process group: allows killing the whole tree
        )
    except FileNotFoundError:
        if executor == "opencode":
            return {"status": "error", "message": "opencode CLI not found on PATH."}
        return {"status": "error", "message": "codebuddy CLI not found on PATH. Install: npm install -g @tencent-ai/codebuddy-code"}
    except PermissionError:
        return {"status": "error", "message": "repo_path is not accessible: %s" % repo_path}

    _register_cli_proc(proc)
    _record_job_cli_pgid(proc.pid)
    out_chunks, err_chunks = [], []
    stream_mode = (getattr(proc, "stdout", None) is not None and
                   hasattr(proc, "wait"))
    if stream_mode:
        seen_progress_sessions = set()

        def _notify_progress(line):
            if not on_progress or not line:
                return
            sid = None
            stripped = line.strip()
            if not stripped:
                return
            try:
                obj = json.loads(stripped)
                acc = []
                _collect_json_values(obj, ("sessionID", "session_id", "sessionId"), acc)
                if acc:
                    sid = acc[0]
            except Exception:
                m = re.search(
                    r'"(?:sessionID|session_id|sessionId)"\s*:\s*"([^"]+)"',
                    stripped)
                if m:
                    sid = m.group(1)
            if sid and sid not in seen_progress_sessions:
                seen_progress_sessions.add(sid)
                try:
                    on_progress(sid)
                except Exception:
                    pass

        def _drain(stream, chunks, notify=False):
            try:
                for line in iter(stream.readline, ""):
                    chunks.append(line)
                    if notify:
                        try:
                            _notify_progress(line)
                        except Exception:
                            pass
            except Exception:
                pass
            finally:
                try:
                    stream.close()
                except Exception:
                    pass

        out_thread = threading.Thread(
            target=_drain, args=(proc.stdout, out_chunks, True), daemon=True)
        err_thread = threading.Thread(
            target=_drain, args=(proc.stderr, err_chunks), daemon=True)

        out_thread.start()
        err_thread.start()
        ctx = _current_request_ctx()
        cancel_ev = ctx["cancel_event"] if ctx is not None else None
        try:
            if cancel_ev is None:
                proc.wait(timeout=timeout)
            else:
                wait_deadline = started + timeout
                while True:
                    if cancel_ev.is_set():
                        _kill_process_tree(proc)
                        out_thread.join(timeout=2)
                        err_thread.join(timeout=2)
                        try:
                            proc.wait(timeout=2)
                        except Exception:
                            pass
                        _unregister_cli_proc(proc)
                        return {
                            "status": "cancelled",
                            "duration_seconds": round(time.time() - started),
                            "message": "Request cancelled by MCP client.",
                        }
                    left = wait_deadline - time.time()
                    if left <= 0:
                        raise subprocess.TimeoutExpired(cmd, timeout)
                    try:
                        proc.wait(timeout=min(0.5, left))
                        break
                    except subprocess.TimeoutExpired:
                        continue
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc)
            out_thread.join(timeout=2)
            err_thread.join(timeout=2)
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
            _unregister_cli_proc(proc)
            return _timeout_result(
                timeout, started, proc,
                "".join(out_chunks), "".join(err_chunks), executor)
        out_thread.join(timeout=2)  # short join avoids hanging on inherited pipes
        err_thread.join(timeout=2)
        out = "".join(out_chunks)
        err = "".join(err_chunks)
    else:
        # Legacy/mock Popen without line-readable pipes: fall back to communicate.
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc)
            out = ""
            err = ""
            try:
                proc.communicate(timeout=5)
            except Exception:
                pass
            _unregister_cli_proc(proc)
            return _timeout_result(timeout, started, proc, out, err, executor)

    _unregister_cli_proc(proc)
    duration = round(time.time() - started)
    out = (out or "").strip()
    err = (err or "").strip()

    result_text, is_error, session_id = _parse_output(
        out, err, proc.returncode, executor=executor, lenient=False)
    if (is_error or proc.returncode != 0) and err and err not in result_text:
        result_text = (result_text + "\n" + err).strip() if result_text and result_text != "(no output)" else err

    # auth prompt can surface on stderr when JSON parsing fails entirely;
    # only trust auth keywords on error exits or short outputs, otherwise a
    # successful task that merely reads/mentions auth strings in source code
    # (e.g. "/login", "unauthorized") would be misreported as auth_required.
    if (is_error or proc.returncode != 0 or len(result_text) < 400) and not phanthy_model:
        combined = (result_text + "\n" + err).lower()
        auth_signs = ("authentication required", "/login", "not authenticated",
                      "not logged in", "api key required", "no api key",
                      "invalid api key", "unauthorized")
        if any(s in combined for s in auth_signs):
            how = ("请在终端运行 `opencode auth login` 选择服务商并填入 API key。"
                   if executor == "opencode"
                   else "请在终端运行 `codebuddy` 进入交互模式后执行 /login 完成认证。")
            return {
                "status": "auth_required",
                "duration_seconds": duration,
                "message": "%s CLI 未登录或凭据无效。%s" % (executor, how),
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
    status = result.get("status")
    if status == "timeout":
        return "timeout"
    if status == "auth_required":
        return "auth"
    text = (result.get("result") or result.get("message") or "").strip()
    lower = text.lower()

    if status == "error":
        if any(s.lower() in lower for s in MODEL_REJECTED_SIGNS):
            return "model_rejected"
        if any(s.lower() in lower for s in RATE_LIMIT_SOFT_SIGNS):
            return "rate_limit_soft"
        if any(s.lower() in lower for s in RATE_LIMIT_HARD_SIGNS):
            return "rate_limit_hard"
        if any(s.lower() in lower for s in NETWORK_SIGNS):
            return "network"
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
        if any(s.lower() in head for s in MODEL_REJECTED_SIGNS):
            return "model_rejected"
        if any(s.lower() in head for s in RATE_LIMIT_SOFT_SIGNS):
            return "rate_limit_soft"
        if any(s.lower() in head for s in RATE_LIMIT_HARD_SIGNS):
            return "rate_limit_hard"
        if any(s.lower() in head for s in NETWORK_SIGNS):
            return "network"
    return None  # success


CLASSIFY_PROMPT = (
    "你是任务分类器。根据下面声明的任务类型与指令内容，判断该任务真正属于哪一类，"
    "只回答一个词，不要任何其他内容：\n"
    "- code：需要写代码、改代码、审代码、跑构建或测试等编码工作\n"
    "- general：查资料、总结、写文档、分析对比等非编码工作\n"
    "- free：仅限纯文本产出任务（翻译、格式转换、总结、机械改写等无需动文件的活）；"
    "凡是需要创建或修改文件、执行命令的任务一律不得判 free，应判 code 或 general\n\n"
    "声明类型：{declared}\n"
    "指令：{instruction}"
)


def classify_slot(instruction, declared_type, timeout, repo_path):
    """Ask the free slot model to judge the real task category before slot
    routing. Returns 'code' | 'general' | 'free', or None on any failure
    (fallback: route by the planner's declared type). Never retries."""
    cfg = load_config()
    slots = cfg.get("opencode_model_slots") or {}
    judge_model = slots.get("free")
    if not judge_model:
        return None
    declared = {"write_code": "write_code（编码）", "review_code": "review_code（编码评审）"}.get(
        declared_type, "general（非编码）")
    prompt = CLASSIFY_PROMPT.format(declared=declared,
                                    instruction=instruction[:1500])
    try:
        result = _run_once(prompt, repo_path, int(timeout), model=judge_model,
                           executor="opencode")
    except Exception:
        return None
    text = (result.get("result") or "").strip().lower()
    if not text or result.get("status") != "done":
        return None
    first = text.splitlines()[0] if text else ""
    if "free" in first or "免费" in first or "零成本" in first:
        return "free"
    if "code" in first or "编码" in first:
        return "code"
    if "general" in first or "杂" in first or "一般" in first:
        return "general"
    return None


OPENCODE_FREE_MODEL = "opencode/deepseek-v4.1-flash-free"
OPENCODE_DS41_MODEL = "opencode-go/deepseek-v4.1-flash"


def run_task(prompt, repo_path, timeout, model=None, fallback_chain=None,
             resume=None, executor="codebuddy", explicit_model=False,
             on_progress=None):
    """Run with failure classification and recovery. All recovery attempts
    share the `timeout` budget. Strategy:
      - hard rate limit  -> next model in fallback chain (immediately)
      - soft overload    -> retry same model once after a short delay, then chain
      - network errors   -> retry same model with backoff (network_retries)
      - auth / other     -> stop, report
    `resume` continues a previous CLI session (saves the executor from
    re-understanding the project); it is dropped after the first failed
    attempt in case the session no longer exists.
    Models rate-limited recently are remembered (shared via rate_limits.json
    across processes) so the auto-default can skip them on the next task.
    For opencode every cooled model in the priority chain is skipped; once a
    higher-priority model's cooldown expires the very next call (and retry
    loop iteration) switches back to it. With prefer_free enabled, targeting
    ds4.1 while free is available runs free first with ds4.1 as fallback."""
    cfg = load_config()
    if not model:
        model = cfg.get("opencode_default_model" if executor == "opencode" else "default_model")
    skipped_primary = None
    ttl = float(cfg.get("rate_limit_memory_minutes", 10)) * 60
    _load_rate_limits()
    now = time.time()
    full_chain = fallback_chain if fallback_chain is not None else cfg.get(
        "opencode_fallback_models" if executor == "opencode" else "fallback_models", [])
    full_chain = list(full_chain or [])

    def _rl_key(m):
        return "%s:%s" % (executor, m) if m else None

    def _is_cooling(m, at):
        k = _rl_key(m)
        if not k:
            return False
        with _STATE_LOCK:
            exp = RATE_LIMIT_MEMORY.get(k)
        return bool(exp is not None and exp > at)

    def _first_available(models, at):
        for m in models:
            if m and not _is_cooling(m, at):
                return m
        return None

    def _earliest_expiry(models):
        with _STATE_LOCK:
            return min(models, key=lambda m: RATE_LIMIT_MEMORY.get(
                _rl_key(m), float("inf")))

    priority_order = None
    if executor == "opencode":
        base = []
        for m in [model] + full_chain:
            if m and m not in base:
                base.append(m)
        prefer_free = bool(cfg.get("opencode_prefer_free_when_available", True))
        if (prefer_free and OPENCODE_DS41_MODEL in base
                and OPENCODE_FREE_MODEL not in base):
            base.insert(base.index(OPENCODE_DS41_MODEL), OPENCODE_FREE_MODEL)
        priority_order = base
        if model:
            initial = model
            chosen = _first_available(priority_order, now)
            if chosen is None and priority_order:
                chosen = _earliest_expiry(priority_order)
            if chosen:
                if chosen != initial and _is_cooling(initial, now):
                    skipped_primary = initial
                model = chosen
        rl_key = _rl_key(model)
        chain = [m for m in priority_order if m != model]
    else:
        rl_key = _rl_key(model)
        rl_hit = bool(rl_key and _is_cooling(model, now) and not explicit_model)
        if rl_hit:
            if full_chain:  # empty chain -> keep the default, let it fail honestly
                skipped_primary = model
                model = full_chain[0]
                rl_key = _rl_key(model)
                full_chain = full_chain[1:]
        chain = [m for m in full_chain if m != model]

    deadline = time.time() + timeout
    attempts = []
    net_retries = 0
    max_net_retries = int(cfg.get("network_retries", 2))
    backoffs = cfg.get("network_backoff_seconds", [3, 8])
    overload_delay = float(cfg.get("overload_retry_delay_seconds", 5))
    overload_retried = False
    resume_active = resume
    last_session_id = None
    result = None

    def _pick_fallback():
        nonlocal chain
        if not chain:
            return None
        if executor == "opencode":
            at = time.time()
            chosen = _first_available(chain, at)
            if chosen is None:
                chosen = _earliest_expiry(chain)
            chain = [c for c in chain if c != chosen]
            return chosen
        return chain.pop(0)

    def _switch_fallback():
        nonlocal model, rl_key
        nxt = _pick_fallback()
        if not nxt:
            return False
        model = nxt
        rl_key = _rl_key(model)
        return True

    def _refresh_opencode_model():
        """Before a retry iteration, switch back to a higher-priority opencode
        model whose cooldown just expired (free/ds4.1 recovery)."""
        nonlocal model, rl_key, chain
        if executor != "opencode" or not priority_order or not attempts:
            return
        if model not in priority_order:
            return
        idx = priority_order.index(model)
        at = time.time()
        recovered = None
        for higher in priority_order[:idx]:
            if not _is_cooling(higher, at):
                recovered = higher
                break
        if not recovered:
            return
        old = model
        if old and old not in chain:
            chain.append(old)
            order_idx = {m: i for i, m in enumerate(priority_order)}
            chain.sort(key=lambda m: order_idx.get(m, len(order_idx)))
        model = recovered
        rl_key = _rl_key(model)
        chain = [m for m in chain if m != model]

    while True:
        if _is_request_cancelled():
            result = {
                "status": "cancelled",
                "duration_seconds": round(time.time() - (deadline - timeout)),
                "message": "Request cancelled by MCP client.",
            }
            if last_session_id:
                result["session_id"] = last_session_id
            break
        remaining = int(deadline - time.time())
        if remaining < 20:
            result = {
                "status": "timeout",
                "duration_seconds": round(time.time() - (deadline - timeout)),
                "message": ("Time budget exhausted during recovery attempts (%d tries done). "
                            "Split the task into smaller steps or increase timeout_seconds." % len(attempts)),
            }
            if last_session_id:
                result["session_id"] = last_session_id
            break

        _refresh_opencode_model()
        if on_progress is not None:
            try:
                result = _run_once(prompt, repo_path, remaining, model,
                                   resume=resume_active, executor=executor,
                                   on_progress=on_progress)
            except TypeError as e:
                if "on_progress" not in str(e):
                    raise
                result = _run_once(prompt, repo_path, remaining, model,
                                   resume=resume_active, executor=executor)
        else:
            result = _run_once(prompt, repo_path, remaining, model,
                               resume=resume_active, executor=executor)
        if result.get("session_id"):
            last_session_id = result["session_id"]
        if result.get("status") == "cancelled" or _is_request_cancelled():
            result["status"] = "cancelled"
            break
        kind = _classify(result)
        attempts.append({
            "model": model,
            "status": result.get("status"),
            "class": kind or "success",
            "duration_seconds": result.get("duration_seconds"),
            "resumed": bool(resume_active),
        })
        if kind == "model_rejected":
            _remember_rate_limit(rl_key, result, max(ttl, 3600))
            if _switch_fallback():
                continue
            break
        if kind is not None and resume_active and kind not in ("auth", "timeout"):
            if kind in ("rate_limit_hard", "rate_limit_soft"):
                _remember_rate_limit(rl_key, result, ttl)
            if kind == "rate_limit_hard" and _switch_fallback():
                # rate limiting is not a stale-session symptom: keep the
                # resume session when falling back to another model
                continue
            # The resumed session is stale/gone (or failed for a transient
            # reason): drop it and retry once as a fresh session.
            resume_active = None
            continue

        if kind is None:
            break  # success
        if kind == "auth":
            break
        if kind == "timeout":
            # Never degrade a timed-out resumed session by re-running fresh:
            # keep the partial output and session id intact for the planner.
            break
        if kind in ("rate_limit_hard", "rate_limit_soft"):
            _remember_rate_limit(rl_key, result, ttl)
        if kind == "rate_limit_hard":
            if _switch_fallback():
                continue
            break
        if kind == "rate_limit_soft":
            if not overload_retried:
                overload_retried = True
                time.sleep(min(overload_delay, max(remaining - 20, 0)))
                continue
            if _switch_fallback():
                continue
            break
        if kind == "network":
            # pcl/Phanthy ECONNREFUSED means the launched opencode could not
            # reach its proxy/backend: don't burn retries on the same broken
            # path, fast-forward to the next fallback model instead.
            low_text = (result.get("result") or result.get("message") or "").lower()
            if (executor == "opencode" and _is_phanthy_model(model)
                    and "econnrefused" in low_text):
                _remember_rate_limit(rl_key, result, ttl)
                if _switch_fallback():
                    continue
                break
            if net_retries < max_net_retries:
                delay = min(backoffs[min(net_retries, len(backoffs) - 1)], max(remaining - 20, 0))
                net_retries += 1
                if delay > 0:
                    time.sleep(delay)
                continue
            # retries exhausted: a different model hits a different backend,
            # so keep walking the fallback chain before giving up
            if _switch_fallback():
                continue
            break
        break  # other / hung

    result["executor"] = executor
    result["resumed_session"] = bool(resume_active)
    # On timeout, surface the session id so the planner can resume the same
    # session and continue from the partially captured progress.
    if result.get("status") == "timeout":
        if result.get("session_id"):
            result["resume_session"] = result["session_id"]
        elif resume:
            result.setdefault("resume_session", resume)
    # Always surface the model that actually ran, even on a clean first-attempt
    # success (attempts is only attached when recovery happened), so the
    # planner can audit the routing against `routed_by` and the ledger.
    if model:
        result["model"] = model
    else:  # no model pinned: the CLI's own default
        result["model"] = load_config().get(
            "opencode_default_model" if executor == "opencode" else "default_model")
        result["model_source"] = "cli_default"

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
    final_model = result.get("model") or (attempts[-1]["model"] if attempts else (requested_model or load_config().get("default_model")))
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
        "- 执行器: %s ｜ 模型: %s %s\n"
        "- 状态: %s ｜ 耗时 %ss ｜ session: %s%s\n"
        "- 指令: %s\n"
        "- 结果摘要:\n%s\n"
    ) % (ts, task_args.get("type", "general"), repo_path,
         result.get("executor", "codebuddy"),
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
                    "description": "Max execution time in seconds (default 600, max 1800).",
                },
                "executor": {
                    "type": "string",
                    "enum": ["auto", "codebuddy", "opencode"],
                    "description": (
                        "Which CLI executor runs the task. 'auto' (default) uses the "
                        "configured default executor. 'codebuddy' = WorkBuddy Code CLI "
                        "(Tencent models). 'opencode' = OpenCode CLI (Anthropic/OpenAI/"
                        "Google/... via your own `opencode auth login` credentials); its "
                        "model aliases (claude/gpt/gemini/kimi/...) resolve against the "
                        "live `opencode models` list."
                    ),
                },
                "model": {
                    "type": "string",
                    "description": (
                        "Executor model; nicknames/aliases are auto-resolved per executor "
                        "(ds, dsv41flash, glm, kimi, ... for codebuddy; claude, gpt, "
                        "gemini, ... for opencode; 'free' = zero-cost slot). Omit or 'auto' "
                        "to use the slot/default model for the task type."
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
                "background": {
                    "type": "boolean",
                    "description": (
                        "Run detached as a background job (returns {status:'queued', job_id} "
                        "immediately; the job keeps running even across restarts, cap "
                        "background_max_seconds, default 6h). Use for long tasks (large-scale "
                        "file enumeration/search on slow storage, big reviews) that would "
                        "exceed ~30 minutes. Poll with workbuddy_poll_jobs."
                    ),
                },
            },
            "required": ["type", "repo_path", "instruction"],
        },
    },
    {
        "name": "workbuddy_poll_jobs",
        "description": (
            "Check background jobs launched via run_task(background=true). Pass job_id "
            "for one job's full result, or omit it to list recent jobs (status, elapsed, "
            "summary, full_report_path, resume_session). Poll sparingly — every few "
            "minutes for long-running jobs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Specific job to inspect. Omit to list recent jobs.",
                },
                "last_n": {
                    "type": "integer",
                    "description": "How many recent jobs to list when job_id is omitted (default 5, max 20).",
                },
            },
        },
    },
    {
        "name": "workbuddy_cancel_job",
        "description": "Kill a queued/running background job (by job_id) and mark it cancelled.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Job to cancel."},
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "workbuddy_steer_job",
        "description": (
            "Redirect a queued/running background job (or continue a finished one) with "
            "new user guidance. Cancels the old job if still active, then starts a new "
            "task with the original type/repo/executor and resumes its captured session."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Original job to steer."},
                "instruction": {
                    "type": "string",
                    "description": "New user guidance to append to the original instruction.",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": "Max execution time for the new task (default 600, max 1800).",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model override for the new task.",
                },
                "background": {
                    "type": "boolean",
                    "description": "Run the new task in background (default true).",
                },
            },
            "required": ["job_id", "instruction"],
        },
    },
    {
        "name": "workbuddy_maintain",
        "description": (
            "Bridge maintenance and troubleshooting: diagnose runtime/CLI/job health, "
            "reconcile stale jobs, prune old jobs/reports, or clear rate-limit memory."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["diagnose", "reconcile_jobs", "prune", "clear_rate_limits"],
                    "description": "Maintenance action (default diagnose).",
                },
            },
        },
    },
    {
        "name": "workbuddy_set_models",
        "description": (
            "Switch the bridge's executor and/or models. 'executor' selects the CLI "
            "(codebuddy or opencode). 'default_model' and 'fallback_models' apply to "
            "the executor selected by this call's 'executor' param (or the current "
            "default executor) — the two executors keep separate model namespaces. "
            "Accepts the same aliases as run_task. Settings persist in config.json "
            "and take effect immediately."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "executor": {
                    "type": "string",
                    "enum": ["codebuddy", "opencode"],
                    "description": "Switch the default executor CLI. Omit to keep current.",
                },
                "default_model": {
                    "type": "string",
                    "description": "New default model for the selected executor (alias or full ID). Omit to keep current.",
                },
                "fallback_models": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "New ordered rate-limit fallback chain for the selected executor. Omit to keep current.",
                },
                "opencode_slots": {
                    "type": "object",
                    "properties": {
                        "code": {"type": "string", "description": "Model for write_code/review_code subtasks."},
                        "general": {"type": "string", "description": "Model for non-coding chores (research, summaries, long docs)."},
                        "free": {"type": "string", "description": "Zero-cost model; reachable via model='free'."},
                    },
                    "description": (
                        "opencode task-slot routing (applies when executor is opencode). "
                        "With no model given, write_code/review_code use the 'code' slot "
                        "and general uses the 'general' slot; model='free' always picks "
                        "the 'free' slot."
                    ),
                },
            },
        },
    },
    {
        "name": "workbuddy_get_models",
        "description": "Show current executor, per-executor default models, fallback chains, and recent rate-limit memory.",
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
    if args.get("executor") is not None:
        e = str(args["executor"]).strip().lower()
        if e not in ("codebuddy", "opencode"):
            raise ValueError("executor 只能是 codebuddy 或 opencode")
        cfg["executor"] = e
        changed.append("executor=%s" % e)
    executor = cfg.get("executor", "codebuddy")
    default_key = "opencode_default_model" if executor == "opencode" else "default_model"
    chain_key = "opencode_fallback_models" if executor == "opencode" else "fallback_models"
    resolver = resolve_opencode_model if executor == "opencode" else resolve_model
    if args.get("default_model") is not None:
        raw_default = args["default_model"]
        if not isinstance(raw_default, str) or not raw_default.strip():
            raise ValueError("default_model 必须是非空字符串")
        if executor == "opencode" and raw_default.strip().lower() in ("auto", "default"):
            raise ValueError("opencode default_model 不能设为 auto/default")
        resolved = resolver(raw_default.strip())
        if resolved is None:
            raise ValueError("default_model 不能设为 auto/default")
        if executor == "opencode" and str(resolved).strip().lower() in ("auto", "default"):
            raise ValueError("opencode default_model 不能设为 auto/default")
        cfg[default_key] = resolved
        changed.append("%s=%s" % (default_key, resolved))
    if args.get("fallback_models") is not None:
        fb = args["fallback_models"]
        if not isinstance(fb, list):
            raise ValueError("fallback_models 必须是字符串数组")
        chain = []
        for m in fb:
            if not isinstance(m, str) or not m.strip():
                raise ValueError("fallback_models 元素必须是非空字符串")
            r = resolver(m.strip())
            if r and r not in chain:
                chain.append(r)
        if not chain:
            raise ValueError("fallback_models 不能为空——清空回退链会让限流时无路可退")
        cfg[chain_key] = chain
        changed.append("%s=%s" % (chain_key, chain))
    if args.get("opencode_slots") is not None:
        slots_in = args["opencode_slots"]
        if not isinstance(slots_in, dict):
            raise ValueError("opencode_slots 必须是对象，键为 code/general/free")
        slots = dict(cfg.get("opencode_model_slots") or {})
        for k, v in slots_in.items():
            if k not in OPENCODE_SLOT_KEYS:
                raise ValueError("opencode_slots 键只能是 code/general/free，收到: %s" % k)
            if not isinstance(v, str) or not v.strip():
                raise ValueError("opencode_slots 的值必须是非空字符串")
            resolved_slot = resolve_opencode_model(v.strip())
            if not isinstance(resolved_slot, str) or not resolved_slot.strip():
                raise ValueError("opencode_slots 的值无法解析: %s" % k)
            slots[k] = resolved_slot
        cfg["opencode_model_slots"] = slots
        changed.append("opencode_model_slots=%s" % slots)
    if changed:
        save_config(cfg)
    return {"status": "ok", "changed": changed, "config": cfg}


def tool_get_models():
    cfg = load_config()
    _load_rate_limits()
    now = time.time()
    limited = []
    with _STATE_LOCK:
        expired = [m for m, exp in list(RATE_LIMIT_MEMORY.items()) if exp <= now]
        for m in expired:
            dict.pop(RATE_LIMIT_MEMORY, m, None)
        if expired:
            _save_rate_limits()
        for m, exp in list(RATE_LIMIT_MEMORY.items()):
            if exp > now:
                limited.append({
                    "model": m,
                    "remaining_minutes": round(max(exp - now, 0) / 60.0, 1),
                })
    return {
        "executor": cfg.get("executor", "codebuddy"),
        "config": cfg,
        "recently_rate_limited": limited,
        "note": "default_model/fallback_models 属 codebuddy；opencode_* 属 opencode",
    }


# ------------------------------------------- background jobs (v2.8.0) -------

JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TERMINAL_JOB_STATUSES = ("done", "error", "timeout", "cancelled", "auth_required")


def _validate_job_id(job_id):
    """Allow canonical job ids plus safe custom test ids; reject traversal."""
    if not isinstance(job_id, str) or not job_id:
        raise ValueError("非法 job_id: %r" % (job_id,))
    if ".." in job_id or "/" in job_id or "\\" in job_id or os.sep in job_id:
        raise ValueError("非法 job_id: %r" % (job_id,))
    if not JOB_ID_RE.match(job_id):
        raise ValueError("非法 job_id: %r" % (job_id,))
    return job_id


def _ensure_under_jobs_dir(path):
    base = os.path.realpath(JOBS_DIR)
    target = os.path.realpath(path)
    try:
        inside = os.path.commonpath([base, target]) == base
    except Exception:
        inside = False
    if not inside:
        raise ValueError("job 路径越界: %s" % path)
    return target


def _job_path(job_id):
    job_id = _validate_job_id(job_id)
    return _ensure_under_jobs_dir(os.path.join(JOBS_DIR, "%s.json" % job_id))


def _job_log_path(job_id):
    job_id = _validate_job_id(job_id)
    return _ensure_under_jobs_dir(os.path.join(JOBS_DIR, "%s.log" % job_id))


@contextmanager
def _jobs_lock():
    os.makedirs(JOBS_DIR, exist_ok=True)
    lock_path = os.path.join(JOBS_DIR, ".jobs.lock")
    lock_file = open(lock_path, "a+")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        finally:
            lock_file.close()


def _write_job_unlocked(path, state):
    tmp = "%s.tmp.%d.%s" % (path, os.getpid(), uuid.uuid4().hex)
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def _read_job_unlocked(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _load_job(job_id):
    try:
        return _read_job_unlocked(_job_path(job_id))
    except Exception:
        return None


def _save_job(state):
    """Atomic write so a concurrent poll never reads a half-written state.
    Terminal states are immutable: later writes cannot overwrite them."""
    if not isinstance(state, dict) or "job_id" not in state:
        raise ValueError("job state 缺少 job_id")
    job_id = _validate_job_id(state["job_id"])
    os.makedirs(JOBS_DIR, exist_ok=True)
    with _jobs_lock():
        path = _job_path(job_id)
        existing = _read_job_unlocked(path)
        if isinstance(existing, dict) and existing.get("status") in TERMINAL_JOB_STATUSES:
            return existing
        _write_job_unlocked(path, state)
        return state


def _update_job(job_id, updater):
    """Locked read-modify-write for an existing job state. Returns the
    resulting state, or the untouched terminal state if already finished."""
    job_id = _validate_job_id(job_id)
    os.makedirs(JOBS_DIR, exist_ok=True)
    with _jobs_lock():
        path = _job_path(job_id)
        current = _read_job_unlocked(path)
        if not isinstance(current, dict):
            return None
        if current.get("status") in TERMINAL_JOB_STATUSES:
            return current
        updated = updater(dict(current))
        if updated is None:
            return current
        if not isinstance(updated, dict):
            return current
        updated["job_id"] = job_id
        _write_job_unlocked(path, updated)
        return updated


def _spawn_background_job(args, timeout):
    """Queue the task and launch a detached worker process. The worker
    survives Antigravity/bridge restarts (own session, DEVNULL stdin) and is
    bounded by background_max_seconds instead of the sync call cap."""
    cfg = load_config()
    try:
        max_seconds = int(cfg.get("background_max_seconds", 21600))
    except (TypeError, ValueError):
        max_seconds = 21600
    max_seconds = max(60, min(max_seconds, 86400))
    job_id = time.strftime("%Y%m%d-%H%M%S") + ("-b%04d" % (time.time() * 1000 % 10000))
    state = {
        "job_id": job_id,
        "status": "queued",
        "type": args.get("type", "general"),
        "repo_path": args["repo_path"],
        "instruction": (args.get("instruction") or "")[:300],
        "task_args": args,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "created_epoch": time.time(),
        "max_seconds": max_seconds,
        "pid": None,
        "cli_pgid": None,
    }
    _save_job(state)
    job_path = _job_path(job_id)
    log_path = _job_log_path(job_id)
    try:
        log_file = open(log_path, "w")
        try:
            proc = subprocess.Popen(
                [sys.executable, os.path.abspath(__file__), "--run-job", job_path],
                cwd=BRIDGE_DIR,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            try:
                log_file.close()
            except Exception:
                pass
    except Exception as e:
        def _mark_spawn_error(cur):
            if not cur or cur.get("status") in TERMINAL_JOB_STATUSES:
                return None
            cur["status"] = "error"
            cur["result"] = {"status": "error", "message": "无法启动后台任务进程: %s" % e}
            cur["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            cur["finished_epoch"] = time.time()
            cur.pop("pid", None)
            return cur
        updated = _update_job(job_id, _mark_spawn_error)
        return updated or state

    def _set_parent_pid(cur):
        if not cur or cur.get("status") != "queued":
            return None
        cur["pid"] = proc.pid
        return cur
    _update_job(job_id, _set_parent_pid)
    return {
        "status": "queued",
        "job_id": job_id,
        "background": True,
        "message": ("任务已进入后台执行（独立进程，不受本次调用超时限制，上限 %d 秒）。"
                    "稍后用 workbuddy_poll_jobs 查询进度与结果；无需频繁轮询。"
                    % max_seconds),
        "log_path": log_path,
        "repo_path": args["repo_path"],
    }


def _run_job_worker(job_path):
    """Worker entry (--run-job): execute one queued job to completion."""
    global _CURRENT_JOB_ID
    try:
        with open(job_path, encoding="utf-8") as f:
            state = json.load(f)
        job_id = _validate_job_id(state.get("job_id"))
        if os.path.realpath(job_path) != os.path.realpath(_job_path(job_id)):
            return
    except Exception:
        return

    def _mark_running(cur):
        if not cur or cur.get("status") != "queued":
            return None
        cur["status"] = "running"
        cur["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        cur["pid"] = os.getpid()
        return cur
    st = _update_job(job_id, _mark_running)
    if not st or st.get("status") != "running":
        return  # cancelled or already handled

    def _on_term(signum, frame):
        _kill_active_cli_processes()
        raise SystemExit(143)

    prev_job_id = _CURRENT_JOB_ID
    _CURRENT_JOB_ID = job_id
    old_handler = None
    handler_installed = False
    try:
        try:
            old_handler = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, _on_term)
            handler_installed = True
        except Exception:
            pass
        try:
            max_seconds = int(st.get("max_seconds", 21600))
        except (TypeError, ValueError):
            max_seconds = 21600
        max_seconds = max(60, min(max_seconds, 86400))

        def _on_progress(sid):
            def _upd(cur):
                if not cur or cur.get("status") in TERMINAL_JOB_STATUSES:
                    return None
                if cur.get("session_id") == sid:
                    return None
                cur["session_id"] = sid
                return cur
            try:
                _update_job(job_id, _upd)
            except Exception:
                pass
            try:
                with open(_job_log_path(job_id), "a", encoding="utf-8") as lf:
                    lf.write("[bridge] session_id=%s\n" % sid)
            except Exception:
                pass

        try:
            try:
                result = execute_task(st["task_args"], max_seconds,
                                      on_progress=_on_progress)
            except TypeError as te:
                if "on_progress" not in str(te):
                    raise
                result = execute_task(st["task_args"], max_seconds)
            result["job_id"] = job_id
            result["background"] = True
            txt = result.get("result")
            if isinstance(txt, str) and len(txt) > 4000:
                result["result"] = txt[:4000] + "\n…（后台回执截断，完整报告见 full_report_path）"
            finish_status = result.get("status", "done")
            finish_result = result
        except Exception as e:
            finish_status = "error"
            finish_result = {"status": "error", "message": "后台任务异常: %s" % e}

        def _finish(cur):
            if not cur or cur.get("status") in TERMINAL_JOB_STATUSES:
                return None
            cur["status"] = finish_status
            cur["result"] = finish_result
            cur["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            cur["finished_epoch"] = time.time()
            cur.pop("pid", None)
            cur.pop("cli_pgid", None)
            return cur
        _update_job(job_id, _finish)
    finally:
        _CURRENT_JOB_ID = prev_job_id
        if handler_installed and old_handler is not None:
            try:
                signal.signal(signal.SIGTERM, old_handler)
            except Exception:
                pass


def _job_summary(st, full=False):
    out = {
        "job_id": st.get("job_id"),
        "status": st.get("status"),
        "type": st.get("type"),
        "repo_path": st.get("repo_path"),
        "created_at": st.get("created_at"),
        "instruction": (st.get("instruction") or "")[:120],
    }
    if st.get("status") in ("queued", "running"):
        out["elapsed_seconds"] = round(time.time() - st.get("created_epoch", time.time()))
        out["max_seconds"] = st.get("max_seconds")
    r = st.get("result")
    if r:
        if full:
            out["result"] = r
        else:
            out["result_summary"] = (r.get("result") or r.get("message") or "")[:400]
            for k in ("full_report_path", "resume_session", "routed_by", "model"):
                if r.get(k):
                    out[k] = r[k]
    if st.get("session_id") and not out.get("resume_session"):
        out["session_id"] = st["session_id"]
    if st.get("finished_at"):
        out["finished_at"] = st["finished_at"]
    return out


def _prune_old_jobs(max_age_days=7):
    """Delete terminal job files (and their logs) older than max_age_days to
    keep jobs/ from growing without bound. Never deletes queued/running jobs.
    Best-effort, never raises. Returns the number of removed jobs."""
    cutoff = time.time() - max_age_days * 86400
    removed = 0
    try:
        filenames = list(os.listdir(JOBS_DIR))
    except Exception:
        return removed
    for fn in filenames:
        if not fn.endswith(".json"):
            continue
        job_id = fn[:-5]
        try:
            path = _job_path(job_id)
            if os.path.getmtime(path) >= cutoff:
                continue
            st = _read_job_unlocked(path)
            if not isinstance(st, dict):
                continue
            if st.get("status") not in TERMINAL_JOB_STATUSES:
                continue
            log_path = _job_log_path(job_id)
            try:
                os.remove(path)
                removed += 1
            except Exception:
                pass
            if os.path.exists(log_path):
                try:
                    os.remove(log_path)
                except Exception:
                    pass
        except Exception:
            continue
    return removed


def tool_poll_jobs(args):
    job_id = args.get("job_id")
    if job_id:
        st = _load_job(job_id)
        if not st:
            raise ValueError("job 不存在: %s" % job_id)
        return _job_summary(st, full=True)
    try:
        last_n = int(args.get("last_n", 5))
    except (TypeError, ValueError):
        last_n = 5
    last_n = max(1, min(last_n, 20))
    if not os.path.isdir(JOBS_DIR):
        return {"jobs": [], "message": "暂无后台任务"}
    _prune_old_jobs()
    ids = sorted((fn[:-5] for fn in os.listdir(JOBS_DIR)
                  if fn.endswith(".json")), reverse=True)
    jobs = []
    for jid in ids[:last_n]:
        st = _load_job(jid)
        if st:
            # list mode is always summary-only: full results are per-job
            # (job_id param), otherwise 5 finished jobs ≈ 20k chars per poll
            jobs.append(_job_summary(st, full=False))
    return {"jobs": jobs}


def _pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _pid_is_bridge_worker(pid, job_id):
    """Guard against PID reuse: only signal a live process whose command line
    is this bridge's worker for the exact job_id."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 1 or pid == os.getpid() or not _pid_alive(pid):
        return False
    try:
        proc = subprocess.run(
            ["ps", "-ww", "-p", str(pid), "-o", "command="],
            capture_output=True, text=True, timeout=5,
            stdin=subprocess.DEVNULL,
        )
        cmdline = (proc.stdout or "").strip()
    except Exception:
        return False
    return bool(cmdline) and "bridge_server.py" in cmdline and str(job_id) in cmdline


def _job_resume_session(st):
    """Best-effort session id captured for a job (live field or final result)."""
    if not isinstance(st, dict):
        return None
    sid = st.get("session_id")
    if sid:
        return sid
    r = st.get("result")
    if isinstance(r, dict):
        return r.get("resume_session") or r.get("session_id") or None
    return None


def tool_cancel_job(args):
    job_id = args.get("job_id")
    if not job_id:
        raise ValueError("job_id 必填")
    _validate_job_id(job_id)
    st = _load_job(job_id)
    if not st:
        raise ValueError("job 不存在: %s" % job_id)
    if st.get("status") not in ("queued", "running"):
        sid = _job_resume_session(st)
        return {"status": st["status"], "message": "任务已结束，无需取消",
                "job_id": job_id, "session_id": sid, "resume_session": sid}
    killed = False
    pid = st.get("pid")
    if pid and _pid_is_bridge_worker(pid, job_id):
        pid = int(pid)
        try:
            os.kill(pid, signal.SIGTERM)
            killed = True
        except Exception:
            killed = False
        if killed:
            # give the worker's SIGTERM handler time to terminate its CLI tree
            deadline = time.time() + 1.5
            while time.time() < deadline:
                if not _pid_alive(pid):
                    break
                time.sleep(0.05)
            latest = _load_job(job_id) or st
            cli_pgid = latest.get("cli_pgid") or st.get("cli_pgid")
            if cli_pgid:
                try:
                    os.killpg(int(cli_pgid), signal.SIGKILL)
                except Exception:
                    pass
            if _pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except Exception:
                    pass

    def _mark_cancelled(cur):
        if not cur or cur.get("status") not in ("queued", "running"):
            return None
        cur["status"] = "cancelled"
        cur["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        cur["finished_epoch"] = time.time()
        cur.pop("pid", None)
        cur.pop("cli_pgid", None)
        return cur
    updated = _update_job(job_id, _mark_cancelled) or st
    latest = _load_job(job_id) or updated
    sid = _job_resume_session(latest) or _job_resume_session(updated)
    if updated.get("status") != "cancelled":
        return {"status": updated.get("status"), "message": "任务已结束，无需取消",
                "job_id": job_id, "session_id": sid, "resume_session": sid}
    return {"status": "cancelled", "killed_process": killed,
            "job_id": job_id, "session_id": sid, "resume_session": sid,
            "message": "已取消。已完成的部分输出见 %s" % _job_log_path(job_id)}


def tool_steer_job(args):
    """Append live guidance to a running/queued job (cancel it first, then
    start a new task resuming the captured session) or continue a finished
    job's session with the new instruction."""
    job_id = args.get("job_id")
    if not job_id:
        raise ValueError("job_id 必填")
    _validate_job_id(job_id)
    st = _load_job(job_id)
    if not st:
        raise ValueError("job 不存在: %s" % job_id)
    instruction = (args.get("instruction") or "").strip()
    if not instruction:
        raise ValueError("instruction 不能为空")

    orig_args = st.get("task_args") if isinstance(st.get("task_args"), dict) else {}
    sid = None
    if st.get("status") in ("queued", "running"):
        cancelled = tool_cancel_job({"job_id": job_id})
        sid = cancelled.get("session_id") or cancelled.get("resume_session")
    if not sid:
        sid = _job_resume_session(st)

    orig_instruction = (orig_args.get("instruction") or st.get("instruction") or "").strip()
    if orig_instruction:
        combined = orig_instruction + "\n\n[用户追加引导]\n" + instruction
    else:
        combined = instruction
    cfg = load_config()
    executor = orig_args.get("executor") or cfg.get("executor") or "codebuddy"
    new_args = {
        "type": st.get("type") or orig_args.get("type") or "general",
        "repo_path": st.get("repo_path") or orig_args.get("repo_path"),
        "instruction": combined,
        "executor": executor,
    }
    if args.get("model"):
        new_args["model"] = args["model"]
    if args.get("timeout_seconds") is not None:
        new_args["timeout_seconds"] = args["timeout_seconds"]
    if sid:
        new_args["resume_session"] = sid
    background = args.get("background", True)
    new_args["background"] = True if background is None else bool(background)

    result = handle_call("workbuddy_run_task", new_args)
    if isinstance(result, dict):
        result["steered_from"] = job_id
        result["resumed_session"] = sid
    return result


def _dir_file_stats(path):
    files = 0
    total_bytes = 0
    try:
        names = os.listdir(path)
    except Exception:
        return files, total_bytes
    for fn in names:
        p = os.path.join(path, fn)
        try:
            if os.path.isfile(p):
                files += 1
                total_bytes += os.path.getsize(p)
        except Exception:
            continue
    return files, total_bytes


def _cli_probe_status(bin_func):
    path = None
    try:
        path = bin_func()
    except Exception:
        path = None
    exists = bool(path and os.path.isfile(path))
    executable = bool(exists and os.access(path, os.X_OK))
    return {"path": path, "exists": exists, "executable": executable,
            "available": executable}


def _scan_job_states():
    """Return [(job_id, state)] for all readable jobs/*.json files."""
    out = []
    try:
        names = sorted(fn[:-5] for fn in os.listdir(JOBS_DIR)
                       if fn.endswith(".json"))
    except Exception:
        return out
    for job_id in names:
        st = _load_job(job_id)
        if isinstance(st, dict):
            out.append((job_id, st))
    return out


def _reconcile_stale_jobs():
    """Mark dead queued/running jobs as error after a 15s spawn grace period."""
    now = time.time()
    reclaimed = []
    for job_id, st in _scan_job_states():
        status = st.get("status")
        if status not in ("queued", "running"):
            continue
        try:
            created = float(st.get("created_epoch") or 0)
        except (TypeError, ValueError):
            created = 0
        if now - created <= 15:
            continue
        pid = st.get("pid")
        if pid and _pid_is_bridge_worker(pid, job_id):
            continue

        def _mark_dead(cur):
            if not cur or cur.get("status") not in ("queued", "running"):
                return None
            cur["status"] = "error"
            cur["error"] = "worker_exited_unexpectedly"
            cur["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            cur["finished_epoch"] = time.time()
            cur.pop("pid", None)
            cur.pop("cli_pgid", None)
            return cur

        updated = _update_job(job_id, _mark_dead)
        if (updated and updated.get("status") == "error"
                and updated.get("error") == "worker_exited_unexpectedly"):
            reclaimed.append(job_id)
    return reclaimed


def _prune_old_reports(max_age_days=14, keep_latest=200):
    """Delete reports older than max_age_days beyond the newest keep_latest."""
    cutoff = time.time() - max_age_days * 86400
    entries = []
    try:
        names = os.listdir(REPORTS_DIR)
    except Exception:
        return 0, 0, 0
    for fn in names:
        p = os.path.join(REPORTS_DIR, fn)
        try:
            if os.path.isfile(p):
                entries.append((os.path.getmtime(p), p))
        except Exception:
            continue
    entries.sort(key=lambda item: item[0], reverse=True)
    removed = 0
    freed = 0
    kept = 0
    for idx, (mtime, path) in enumerate(entries):
        if idx < keep_latest or mtime >= cutoff:
            kept += 1
            continue
        try:
            size = os.path.getsize(path)
            os.remove(path)
            removed += 1
            freed += size
        except Exception:
            kept += 1
    return removed, freed, kept


def tool_maintain(args):
    action = str(args.get("action") or "diagnose").strip().lower()
    if action not in ("diagnose", "reconcile_jobs", "prune", "clear_rate_limits"):
        raise ValueError("action 只能是 diagnose/reconcile_jobs/prune/clear_rate_limits")

    if action == "diagnose":
        cfg = load_config()
        gm = tool_get_models()
        active_jobs = 0
        zombie_jobs = 0
        now = time.time()
        for job_id, st in _scan_job_states():
            if st.get("status") not in ("queued", "running"):
                continue
            try:
                created = float(st.get("created_epoch") or 0)
            except (TypeError, ValueError):
                created = 0
            pid = st.get("pid")
            alive = bool(pid and _pid_is_bridge_worker(pid, job_id))
            if alive or now - created <= 15:
                active_jobs += 1
            else:
                zombie_jobs += 1
        jobs_files, jobs_bytes = _dir_file_stats(JOBS_DIR)
        reports_files, reports_bytes = _dir_file_stats(REPORTS_DIR)
        return {
            "action": "diagnose",
            "version": SERVER_VERSION,
            "executor": cfg.get("executor", "codebuddy"),
            "cli_binaries": {
                "codebuddy": _cli_probe_status(_codebuddy_bin),
                "opencode": _cli_probe_status(_opencode_bin),
            },
            "recently_rate_limited": gm.get("recently_rate_limited", []),
            "active_jobs": active_jobs,
            "zombie_jobs": zombie_jobs,
            "jobs": {"files": jobs_files, "bytes": jobs_bytes},
            "reports": {"files": reports_files, "bytes": reports_bytes},
        }

    if action == "reconcile_jobs":
        reclaimed = _reconcile_stale_jobs()
        return {"action": "reconcile_jobs", "reclaimed": reclaimed,
                "count": len(reclaimed)}

    if action == "prune":
        jobs_removed = _prune_old_jobs()
        reports_removed, freed, reports_kept = _prune_old_reports()
        return {
            "action": "prune",
            "jobs_removed": jobs_removed,
            "reports_removed": reports_removed,
            "reports_freed_bytes": freed,
            "reports_kept": reports_kept,
        }

    _load_rate_limits()
    with _STATE_LOCK:
        count = len(RATE_LIMIT_MEMORY)
        dict.clear(RATE_LIMIT_MEMORY)
        _save_rate_limits({})
    return {"action": "clear_rate_limits", "cleared": count, "count": count}


# -------------------------------------------------------------- dispatch ---

def execute_task(args, timeout, on_progress=None):
    """Full pipeline shared by synchronous calls and background workers:
    slot routing, run with failure recovery, brief/full detail handling,
    report persistence and ledger append. Returns the result dict."""
    started = time.time()
    repo_path = args["repo_path"]
    instruction = (args.get("instruction") or "").strip()
    prompt = compose_prompt(args["type"], instruction)
    cfg = load_config()
    executor = args.get("executor") or cfg.get("executor") or "codebuddy"
    if executor == "auto":
        executor = cfg.get("executor", "codebuddy")
    if executor not in ("codebuddy", "opencode"):
        raise ValueError("executor 只能是 codebuddy 或 opencode")
    model_arg = resolve_model(args.get("model")) if args.get("model") not in (None, "auto") else None
    explicit_model = bool(model_arg)
    routed_by = None
    if executor == "opencode":
        if model_arg:
            model = resolve_opencode_model(model_arg)
            routed_by = "explicit"
        else:
            # slot routing; optionally pre-classify with the free slot to
            # catch a miscategorized task from the planner
            slots = cfg.get("opencode_model_slots") or {}
            declared = "code" if args["type"] in ("write_code", "review_code") else "general"
            verdict = None
            if cfg.get("opencode_auto_classify", True):
                classify_timeout = min(
                    int(cfg.get("opencode_classify_timeout_seconds", 60)),
                    max(timeout // 4, 20), timeout)
                verdict = classify_slot(
                    instruction, args["type"], max(classify_timeout, 1),
                    repo_path)
            if verdict in ("code", "general", "free"):
                if verdict == "free" and args["type"] in ("write_code", "review_code"):
                    # free-slot guard: never let auto-classification send code
                    # work to the zero-cost slot; force it onto the code slot
                    model = slots.get("code")
                    routed_by = "classifier:free->code"
                else:
                    model = slots.get(verdict)
                    routed_by = "classifier:%s" % verdict
            else:
                model = slots.get(declared) or cfg.get("opencode_default_model")
                routed_by = "declared:%s" % declared
    else:
        model = model_arg
    resume = args.get("resume_session")
    detail = args.get("detail") or "auto"
    elapsed = time.time() - started
    remaining_budget = int(round(timeout - elapsed))
    remaining_budget = max(remaining_budget, min(30, timeout))
    remaining_budget = min(remaining_budget, timeout)
    try:
        extra = {"explicit_model": explicit_model}
        if on_progress is not None:
            extra["on_progress"] = on_progress
        result = run_task(prompt, repo_path, remaining_budget, model=model, resume=resume,
                          executor=executor, **extra)
    except TypeError as e:
        # legacy monkeypatched run_task without explicit_model/on_progress kwargs
        msg = str(e)
        if "on_progress" in msg:
            try:
                result = run_task(prompt, repo_path, remaining_budget, model=model,
                                  resume=resume, executor=executor,
                                  explicit_model=explicit_model)
            except TypeError as e2:
                if "explicit_model" not in str(e2):
                    raise
                result = run_task(prompt, repo_path, remaining_budget, model=model,
                                  resume=resume, executor=executor)
        elif "explicit_model" in msg:
            result = run_task(prompt, repo_path, remaining_budget, model=model, resume=resume,
                              executor=executor)
        else:
            raise
    if routed_by:
        result["routed_by"] = routed_by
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


def handle_call(name, args):
    if name == "workbuddy_run_task":
        repo_path = args.get("repo_path") or ""
        if not repo_path.startswith("/"):
            raise ValueError("repo_path must be an absolute path")
        if not os.path.isdir(repo_path):
            # pre-validate: otherwise a bad cwd surfaces later as a misleading
            # "CLI not found" FileNotFoundError from subprocess
            raise ValueError("repo_path 不存在或不是目录: %s" % repo_path)
        instruction = (args.get("instruction") or "").strip()
        if not instruction:
            raise ValueError("instruction 不能为空")
        compose_prompt(args.get("type") or "", instruction)  # validates type
        # fail fast on a bad executor: otherwise the mistake only surfaces
        # when the worker starts, discovered one poll later
        cfg0 = load_config()
        executor0 = args.get("executor") or cfg0.get("executor") or "codebuddy"
        if executor0 == "auto":
            executor0 = cfg0.get("executor", "codebuddy")
        if executor0 not in ("codebuddy", "opencode"):
            raise ValueError("executor 只能是 codebuddy 或 opencode")
        try:
            timeout_raw = int(args.get("timeout_seconds", 600))
        except (TypeError, ValueError):
            timeout_raw = 600
        timeout = max(30, min(timeout_raw, 1800))
        if args.get("background"):
            return _spawn_background_job(args, timeout)
        return execute_task(args, timeout)
    if name == "workbuddy_poll_jobs":
        return tool_poll_jobs(args)
    if name == "workbuddy_cancel_job":
        return tool_cancel_job(args)
    if name == "workbuddy_steer_job":
        return tool_steer_job(args)
    if name == "workbuddy_maintain":
        return tool_maintain(args)
    if name == "workbuddy_set_models":
        return tool_set_models(args)
    if name == "workbuddy_get_models":
        return tool_get_models()
    if name == "workbuddy_read_ledger":
        return read_ledger(args.get("last_n", 5))
    raise ValueError("Unknown tool: %s" % name)


def main():
    def _emit(resp):
        try:
            payload = json.dumps(resp) + "\n"
            with _STDOUT_LOCK:
                sys.stdout.write(payload)
                sys.stdout.flush()
            return True
        except BrokenPipeError:
            _cancel_all_inflight()
            return False

    worker_threads = []

    def _run_tool_call(req_id, tool_name, tool_args, ctx):
        _REQUEST_LOCAL.ctx = ctx
        try:
            try:
                result = handle_call(tool_name, tool_args)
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
            if not ctx["cancel_event"].is_set():
                _emit(resp)
        finally:
            _REQUEST_LOCAL.ctx = None
            with _INFLIGHT_LOCK:
                _INFLIGHT_REQS.pop(req_id, None)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            if not _emit({"jsonrpc": "2.0", "id": None,
                          "error": {"code": -32700, "message": "Parse error"}}):
                return  # client closed the stream; nothing left to serve
            continue
        if not isinstance(msg, dict):
            if not _emit({"jsonrpc": "2.0", "id": None,
                          "error": {"code": -32600, "message": "Invalid Request"}}):
                return
            continue
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params")
        if req_id is None:
            if method == "notifications/cancelled" and isinstance(params, dict):
                target_id = params.get("requestId")
                if target_id is not None:
                    _cancel_request(target_id)
            continue  # notification
        if params is None:
            params = {}
        elif not isinstance(params, dict):
            if not _emit({"jsonrpc": "2.0", "id": req_id,
                          "error": {"code": -32600,
                                    "message": "Invalid Request: params must be an object"}}):
                return
            continue
        if method == "initialize":
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "workbuddy-bridge", "version": SERVER_VERSION},
                },
            }
            if not _emit(resp):
                return
        elif method == "tools/list":
            if not _emit({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}):
                return
        elif method == "tools/call":
            # Dispatch each tools/call in its own worker thread so a long-running
            # synchronous workbuddy_run_task in one conversation never blocks
            # ping, workbuddy_maintain, workbuddy_poll_jobs, or another
            # conversation's tool calls (which previously caused MCP client
            # timeoutSeconds deadline exceeded errors).
            ctx = {"cancel_event": threading.Event(), "procs": set()}
            with _INFLIGHT_LOCK:
                _INFLIGHT_REQS[req_id] = ctx
            t = threading.Thread(
                target=_run_tool_call,
                args=(req_id, params.get("name"),
                      params.get("arguments") or params.get("args") or {}, ctx),
                daemon=True,
            )
            worker_threads = [w for w in worker_threads if w.is_alive()]
            worker_threads.append(t)
            t.start()
        elif method == "ping":
            if not _emit({"jsonrpc": "2.0", "id": req_id, "result": {}}):
                return
        else:
            if not _emit({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": "Method not found: %s" % method},
            }):
                return

    # stdin closed (EOF): wait for any in-flight tool calls to finish writing
    # their responses before exiting cleanly.
    for w in worker_threads:
        w.join()


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--run-job":
        _run_job_worker(sys.argv[2])
        sys.exit(0)
    main()
