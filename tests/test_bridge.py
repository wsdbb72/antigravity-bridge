#!/usr/bin/env python3
"""Regression tests (mocked CLI): core v2.4 behaviour + opencode executor,
slot routing, pre-classification and MCP-layer handling. Runs offline and
never touches the real config / ledger / reports. Exit code 1 on failure."""
import json, os, sys, types, unittest, subprocess
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bridge_server as B
import datetime, time

_REAL_RUN_ONCE = B._run_once
_REAL_OPENCODE_BIN = B._opencode_bin

# --- 0. isolation: never touch the real config / ledger / reports ---
import os, shutil, tempfile
_TMP = tempfile.mkdtemp(prefix="bridge_test_")
shutil.copy(B.CONFIG_PATH, os.path.join(_TMP, "config.json"))
B.CONFIG_PATH = os.path.join(_TMP, "config.json")
B.LEDGER_PATH = os.path.join(_TMP, "LEDGER.md")
B.REPORTS_DIR = os.path.join(_TMP, "reports")
os.makedirs(B.REPORTS_DIR, exist_ok=True)
B.JOBS_DIR = os.path.join(_TMP, "jobs")
B.RATE_LIMITS_PATH = os.path.join(_TMP, "rate_limits.json")
try:
    os.remove(B.RATE_LIMITS_PATH)
except FileNotFoundError:
    pass

PASS, FAIL = [], []
def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name + (" :: " + str(extra) if extra and not cond else ""))

# --- 1. v2.4 core: model aliases intact ---
check("codebuddy bin resolvable", bool(B._codebuddy_bin()))
check("opencode bin resolvable", bool(B._opencode_bin()))
check("alias ds", B.resolve_model("ds") == "deepseek-v4.1-flash")
check("alias 深度求索", B.resolve_model("深度求索") == "deepseek-v4.1-flash")
check("alias auto->None", B.resolve_model("auto") is None)
check("alias glm53flash", B.resolve_model("glm53flash") == "glm-5.3-flash")
check("custom-local passthrough", B.resolve_model("custom-local:foo") == "custom-local:foo")

# --- 2. opencode model resolution ---
check("oc slash passthrough", B.resolve_opencode_model("anthropic/claude-x") == "anthropic/claude-x")
models = B._opencode_models()
print("live opencode models (first 5):", models[:5])
prov = B.OPENCODE_PROVIDER_ALIASES.get("claude")
check("oc provider alias claude", prov == "anthropic")
r = B.resolve_opencode_model("claude")
check("oc claude resolves or passthrough", isinstance(r, str) and (r.startswith("anthropic/") or "/" in r), r)
r2 = B.resolve_opencode_model("totally-unknown-model")
check("oc unknown passthrough", r2 == "totally-unknown-model")

# --- 3. _run_once opencode NDJSON parsing (mock Popen) ---
class FakeProc:
    def __init__(self, out, err="", rc=0):
        self._out, self._err, self._rc = out, err, rc
        self.pid = 12345
        self.returncode = rc
    def communicate(self, timeout=None):
        return self._out, self._err
    def kill(self): pass

ndjson = "\n".join([
    json.dumps({"type":"step_start","sessionID":"ses_abc123","parts":[]}),
    json.dumps({"type":"text","text":"第一行结论：修复完成。"}),
    json.dumps({"type":"text","text":"- 改动了 a.py\n- 测试通过"}),
])
orig_popen = B.subprocess.Popen
B.subprocess.Popen = lambda cmd, **kw: FakeProc(ndjson)
# fake bin exists check
B._opencode_bin = lambda: "/fake/opencode"
r = B._run_once("hi", "/tmp", 60, model=None, executor="opencode")
B.subprocess.Popen = orig_popen
check("oc ndjson status done", r.get("status") == "done", r)
check("oc ndjson session", r.get("session_id") == "ses_abc123", r)
check("oc ndjson text", "修复完成" in (r.get("result") or ""), r.get("result"))

# auth failure classification for opencode
B.subprocess.Popen = lambda cmd, **kw: FakeProc("", "Error: not authenticated. Run opencode auth login", 1)
r = B._run_once("hi", "/tmp", 60, model=None, executor="opencode")
B.subprocess.Popen = orig_popen
check("oc auth detected", r.get("status") == "auth_required", r)
check("oc auth msg mentions auth login", "opencode auth login" in (r.get("message") or ""), r.get("message"))

# --- 4. run_task executor wiring (mock _run_once) ---
B.RATE_LIMIT_MEMORY.clear()
calls = []
def fake_run_once(prompt, repo, timeout, model, resume=None, executor="codebuddy"):
    calls.append((executor, model, resume))
    if model == "m1":
        return {"status": "error", "result": "rate limit exceeded", "duration_seconds": 1}
    return {"status": "done", "result": "ok 完成", "duration_seconds": 1, "session_id": "s1"}
orig = B._run_once
B._run_once = fake_run_once
r = B.run_task("p", "/tmp", 100, model="m1", fallback_chain=["m2"], executor="opencode")
B._run_once = orig
check("rt oc fallback walked", [c[1] for c in calls] == ["m1", "m2"], calls)
check("rt oc executor tag", r.get("executor") == "opencode")
check("rt oc rl memory key", "opencode:m1" in B.RATE_LIMIT_MEMORY, dict(B.RATE_LIMIT_MEMORY))

# codebuddy rl memory key unchanged
B.RATE_LIMIT_MEMORY.clear()
calls.clear()
def fake_run_once2(prompt, repo, timeout, model, resume=None, executor="codebuddy"):
    calls.append((executor, model))
    if model == "deepseek-v4.1-flash":
        return {"status": "error", "result": "rate limit exceeded", "duration_seconds": 1}
    return {"status": "done", "result": "ok 完成", "duration_seconds": 1, "session_id": "s2"}
B._run_once = fake_run_once2
B.run_task("p", "/tmp", 100, model="deepseek-v4.1-flash", executor="codebuddy")
B._run_once = orig
check("rt cb key", "codebuddy:deepseek-v4.1-flash" in B.RATE_LIMIT_MEMORY, dict(B.RATE_LIMIT_MEMORY))

# --- 5. MCP layer end-to-end via handle_call ---
B.RATE_LIMIT_MEMORY.clear()
r = B.tool_get_models()
check("gm has executor", r.get("executor") in ("codebuddy", "opencode") and r.get("executor") == B.load_config().get("executor", "codebuddy"))

r = B.tool_set_models({"executor": "opencode", "default_model": "claude", "fallback_models": ["gpt"]})
cfg = r["config"]
check("sm executor switched", cfg["executor"] == "opencode")
check("sm oc default set", isinstance(cfg.get("opencode_default_model"), str) and cfg["opencode_default_model"], cfg.get("opencode_default_model"))
check("sm oc fallback set", isinstance(cfg.get("opencode_fallback_models"), list) and len(cfg["opencode_fallback_models"]) == 1)
r = B.tool_set_models({"executor": "codebuddy"})
check("sm back to codebuddy", B.load_config()["executor"] == "codebuddy")
# restore original config
B.tool_set_models({"default_model": "deepseek-v4.1-flash", "fallback_models": ["glm-5.3-flash", "kimi-k3"]})
B.tool_set_models({"executor": "opencode", "default_model": "opencode-go/deepseek-v4.1-flash",
                   "fallback_models": ["opencode-go/glm-5.3-flash"]})
B.tool_set_models({"executor": "codebuddy"})

try:
    B.tool_set_models({"executor": "o3"})
    check("sm rejects bad executor", False)
except ValueError:
    check("sm rejects bad executor", True)

# --- 6. classify regression (v2.4) ---
check("cls done long report not misclassified",
      B._classify({"status": "done", "result": "评审结论：该模块在 429 场景下需要处理 SSL 重试。" * 5}) is None)
check("cls done one-liner rate limit",
      B._classify({"status": "done", "result": "rate limit exceeded"}) == "rate_limit_hard")
check("cls error network", B._classify({"status": "error", "result": "fetch failed"}) == "network")

# --- 7. opencode slot routing + free-model pre-classification ---
_REAL_APPEND_LEDGER = B.append_ledger
B.append_ledger = lambda *a, **k: None  # keep ledger clean during mocked runs
B.RATE_LIMIT_MEMORY.clear()
slots = B.load_config().get("opencode_model_slots") or {}
seen = []
n_classify = [0]

def fake_slot(prompt, repo, timeout, model, resume=None, executor="codebuddy"):
    if "任务分类器" in prompt:
        n_classify[0] += 1
        ans = fake_slot.next_answer
        if ans is None:
            return {"status": "error", "result": "boom", "duration_seconds": 1}
        return {"status": "done", "result": ans, "duration_seconds": 1, "session_id": None}
    seen.append(model)
    return {"status": "done", "result": "ok 完成", "duration_seconds": 1, "session_id": "x"}

B._run_once = fake_slot
orig = B._run_once  # keep a ref for later restores

# declared general, classifier says code -> routed to code slot
fake_slot.next_answer = "code"
r_cls = B.handle_call("workbuddy_run_task", {"type": "general", "repo_path": "/tmp",
              "instruction": "x", "executor": "opencode"})
r1 = seen[-1]
check("cls verdict code overrides declared", r1 == slots.get("code"), (r1, slots))
check("result carries model actually used", r_cls.get("model") == slots.get("code"), r_cls.get("model"))
check("result carries routed_by", r_cls.get("routed_by") == "classifier:code", r_cls.get("routed_by"))

# declared write_code/review_code, classifier says free -> guard forces code slot
fake_slot.next_answer = "free"
r = B.handle_call("workbuddy_run_task", {"type": "write_code", "repo_path": "/tmp",
                  "instruction": "x", "executor": "opencode"})
check("free guard forces write_code to code slot", seen[-1] == slots.get("code"), (seen[-1], slots))
check("free guard routed_by recorded", r.get("routed_by") == "classifier:free->code", r.get("routed_by"))
r = B.handle_call("workbuddy_run_task", {"type": "review_code", "repo_path": "/tmp",
                  "instruction": "x", "executor": "opencode"})
check("free guard forces review_code to code slot", seen[-1] == slots.get("code"), (seen[-1], slots))
check("free guard review routed_by", r.get("routed_by") == "classifier:free->code", r.get("routed_by"))
# declared general, classifier says free -> still allowed on free slot
r = B.handle_call("workbuddy_run_task", {"type": "general", "repo_path": "/tmp",
                  "instruction": "x", "executor": "opencode"})
check("cls verdict free executes on free slot", seen[-1] == slots.get("free"), (seen[-1], slots))
check("cls routed_by recorded", r.get("routed_by") == "classifier:free", r.get("routed_by"))
# explicit model="free" bypasses the guard even for write_code
r = B.handle_call("workbuddy_run_task", {"type": "write_code", "repo_path": "/tmp",
                  "instruction": "x", "executor": "opencode", "model": "free"})
check("explicit free bypasses guard", seen[-1] == slots.get("free"), (seen[-1], slots))
check("explicit free routed_by explicit", r.get("routed_by") == "explicit", r.get("routed_by"))

# classifier answers garbage -> fallback to declared slot
fake_slot.next_answer = "我不知道"
B.handle_call("workbuddy_run_task", {"type": "general", "repo_path": "/tmp",
              "instruction": "x", "executor": "opencode"})
check("cls garbage falls back to declared", seen[-1] == slots.get("general"), (seen[-1], slots))

# classifier errors -> fallback to declared slot
fake_slot.next_answer = None
B.handle_call("workbuddy_run_task", {"type": "review_code", "repo_path": "/tmp",
              "instruction": "x", "executor": "opencode"})
check("cls error falls back to declared", seen[-1] == slots.get("code"), (seen[-1], slots))

# explicit model -> no classification call at all
before = n_classify[0]
B.handle_call("workbuddy_run_task", {"type": "general", "repo_path": "/tmp",
              "instruction": "x", "executor": "opencode", "model": "ds"})
check("explicit skips classifier", n_classify[0] == before)
r = B.handle_call("workbuddy_run_task", {"type": "general", "repo_path": "/tmp",
                  "instruction": "x", "executor": "opencode", "model": "free"})
check("explicit free alias", seen[-1] == slots.get("free"), (seen[-1], slots))
check("explicit routed_by", r.get("routed_by") == "explicit", r.get("routed_by"))
B._run_once = orig

r = B.tool_set_models({"opencode_slots": {"free": "opencode/muse-ember-1.1-free"}})
check("set_models slots update", r["config"]["opencode_model_slots"]["free"] == "opencode/muse-ember-1.1-free")
B.tool_set_models({"opencode_slots": {"free": "opencode-go/subq-savant-1.4-free"}})
try:
    B.tool_set_models({"opencode_slots": {"bad": "x"}})
    check("set_models rejects bad slot key", False)
except ValueError:
    check("set_models rejects bad slot key", True)

# --- 8. v2.7.0: timeout default 600 / max 1800 ---
run_tool = next(t for t in B.TOOLS if t.get("name") == "workbuddy_run_task")
ts_desc = run_tool["inputSchema"]["properties"]["timeout_seconds"]["description"]
check("timeout schema default 600", "default 600" in ts_desc, ts_desc)
check("timeout schema max 1800", "max 1800" in ts_desc, ts_desc)

seen_timeouts = []
orig_run_task = B.run_task
def fake_run_task(prompt, repo_path, timeout, model=None, fallback_chain=None,
                  resume=None, executor="codebuddy"):
    seen_timeouts.append(timeout)
    return {"status": "done", "result": "ok", "session_id": None}
orig_save_report = B.save_report
B.run_task = fake_run_task
B.save_report = lambda *a, **k: None
r = B.handle_call("workbuddy_run_task", {"type": "general", "repo_path": "/tmp",
                  "instruction": "x", "executor": "codebuddy"})
check("handle_call default timeout 600", seen_timeouts[-1] == 600, seen_timeouts)
r = B.handle_call("workbuddy_run_task", {"type": "general", "repo_path": "/tmp",
                  "instruction": "x", "executor": "codebuddy", "timeout_seconds": 9999})
check("handle_call clamps timeout 1800", seen_timeouts[-1] == 1800, seen_timeouts)
B.run_task = orig_run_task
B.save_report = orig_save_report

# --- 9. v2.7.0: 429 reset time parsing + rate-limit memory ---
tz_utc = datetime.timezone.utc
p1 = B.parse_rate_limit_reset("将在 2026-12-20 20:29:25 UTC+8 重置")
exp1 = datetime.datetime(2026, 12, 20, 12, 29, 25, tzinfo=tz_utc).timestamp()
check("reset parse UTC+8", p1 is not None and abs(p1 - exp1) < 1, p1)
p2 = B.parse_rate_limit_reset("limit resets at 2026-12-20 20:29:25 UTC")
exp2 = datetime.datetime(2026, 12, 20, 20, 29, 25, tzinfo=tz_utc).timestamp()
check("reset parse UTC", p2 is not None and abs(p2 - exp2) < 1, p2)
p3 = B.parse_rate_limit_reset("2026-12-20 20:29:25 UTC-5")
exp3 = datetime.datetime(2026, 12, 21, 1, 29, 25, tzinfo=tz_utc).timestamp()
check("reset parse UTC-5", p3 is not None and abs(p3 - exp3) < 1, p3)
check("reset parse invalid -> None", B.parse_rate_limit_reset("not a reset time") is None)

B.RATE_LIMIT_MEMORY.clear()
future = (datetime.datetime.now(tz_utc) + datetime.timedelta(hours=2)).replace(microsecond=0)
B._remember_rate_limit("opencode:future-model",
                       {"message": "429 将在 %s UTC 重置" % future.strftime("%Y-%m-%d %H:%M:%S")},
                       9999)
check("rl memory uses future reset time",
      abs(B.RATE_LIMIT_MEMORY.get("opencode:future-model", 0) - future.timestamp()) < 2,
      B.RATE_LIMIT_MEMORY)
t0 = time.time()
B._remember_rate_limit("opencode:past-model",
                       {"message": "429 将在 2000-01-01 00:00:00 UTC 重置"}, 60)
check("rl memory past reset falls back TTL",
      t0 + 60 <= B.RATE_LIMIT_MEMORY.get("opencode:past-model", 0) <= time.time() + 60,
      B.RATE_LIMIT_MEMORY)
t0 = time.time()
B._remember_rate_limit("opencode:no-reset-model", {"result": "rate limit exceeded"}, 120)
check("rl memory no reset falls back TTL",
      t0 + 120 <= B.RATE_LIMIT_MEMORY.get("opencode:no-reset-model", 0) <= time.time() + 120,
      B.RATE_LIMIT_MEMORY)
B.tool_get_models()  # prunes expired entries
gm = B.tool_get_models()
entry = next((e for e in gm.get("recently_rate_limited", [])
              if e.get("model") == "opencode:future-model"), None)
check("get_models recently_rate_limited has model/remaining",
      isinstance(entry, dict) and "remaining_minutes" in entry
      and entry.get("model") == "opencode:future-model", gm.get("recently_rate_limited"))
B.RATE_LIMIT_MEMORY.clear()

# --- 10. v2.7.0: timeout preserves partial output + session_id ---
script_path = os.path.join(_TMP, "fake_opencode_timeout.py")
with open(script_path, "w", encoding="utf-8") as f:
    f.write(
        "#!/usr/bin/env python3\n"
        "import json, time\n"
        "print(json.dumps({'type':'step_start','sessionID':'ses_timeout1','parts':[]}), flush=True)\n"
        "print(json.dumps({'type':'text','text':'部分输出内容：已定位问题'}), flush=True)\n"
        "time.sleep(30)\n"
    )
os.chmod(script_path, 0o755)
B._opencode_bin = lambda: script_path
B.subprocess.Popen = orig_popen
r = _REAL_RUN_ONCE("hi", _TMP, 1, model=None, executor="opencode")
check("timeout status", r.get("status") == "timeout", r)
check("timeout session_id extracted", r.get("session_id") == "ses_timeout1", r)
check("timeout partial output preserved",
      "部分输出内容" in (r.get("partial_output") or "")
      and "部分输出内容" in (r.get("result") or ""), r)
check("timeout message mentions sync cap 1800", "sync cap 1800" in (r.get("message") or ""), r.get("message"))

# --- 11. v2.7.0: auth keyword false-positive guard on long success output ---
long_text = ("评审结论：/login 与 unauthorized 只是文档中的示例说明。" * 30)
ndjson_long = "\n".join([
    json.dumps({"type": "step_start", "sessionID": "ses_long1", "parts": []}),
    json.dumps({"type": "text", "text": long_text}),
])
B.subprocess.Popen = lambda cmd, **kw: FakeProc(ndjson_long, "", 0)
r = _REAL_RUN_ONCE("hi", "/tmp", 60, model=None, executor="opencode")
B.subprocess.Popen = orig_popen
check("long success with /login not auth_required",
      r.get("status") == "done" and r.get("session_id") == "ses_long1", r)
check("long success unauthorized not auth_required", "unauthorized" in (r.get("result") or ""), r)

# --- 12. v2.8.0: background jobs ---
B.append_ledger = _REAL_APPEND_LEDGER  # restore: background workers must append
B.JOBS_DIR = os.path.join(_TMP, "jobs")

B.subprocess.Popen = lambda cmd, **kw: FakeProc("", "", 0)  # never launch a real worker
spawn = B.handle_call("workbuddy_run_task", {
    "type": "general", "repo_path": "/tmp",
    "instruction": "后台任务测试", "background": True, "executor": "opencode",
})
B.subprocess.Popen = orig_popen
check("background spawn returns queued+job_id",
      spawn.get("status") == "queued" and spawn.get("job_id"), spawn)

job_id = spawn["job_id"]
job_path = B._job_path(job_id)
check("job state file written", os.path.exists(job_path))
st = B._load_job(job_id)
check("job state queued + task_args", st["status"] == "queued" and "task_args" in st, st)

# run the worker in-process (run_task -> _run_once is mocked above via run_task mocks)
_seen_worker = []
def fake_worker_once(prompt, repo, timeout, model, resume=None, executor="codebuddy"):
    _seen_worker.append((timeout, executor))
    return {"status": "done", "result": "后台完成", "duration_seconds": 1, "session_id": "ses_bg"}
_run_once_saver = B.run_task.__globals__["_run_once"]
B.run_task.__globals__["_run_once"] = fake_worker_once
B._run_job_worker(job_path)
B.run_task.__globals__["_run_once"] = _run_once_saver

st = B._load_job(job_id)
check("worker finished job", st["status"] == "done", st)
check("worker used background_max_seconds budget",
      _seen_worker and _seen_worker[-1][0] > 20000, _seen_worker)
check("worker result carries job_id+background",
      st["result"].get("job_id") == job_id and st["result"].get("background") is True, st)
check("worker appended ledger", "后台任务测试" in open(B.LEDGER_PATH, encoding="utf-8").read())

poll = B.tool_poll_jobs({"job_id": job_id})
check("poll by job_id full result", poll.get("result", {}).get("status") == "done", poll)
lst = B.tool_poll_jobs({"last_n": 5})
check("poll list finds job", any(j["job_id"] == job_id for j in lst.get("jobs", [])), lst)

# cancel: queued job with a fake pid
B._save_job({"job_id": "cancel-test", "status": "running", "pid": None,
             "type": "general", "repo_path": "/tmp", "instruction": "x",
             "created_at": "t", "created_epoch": time.time()})
rc = B.tool_cancel_job({"job_id": "cancel-test"})
check("cancel marks cancelled", rc.get("status") == "cancelled", rc)
check("cancelled job re-poll", B._load_job("cancel-test")["status"] == "cancelled")
try:
    B.tool_poll_jobs({"job_id": "no-such"})
    check("poll unknown job raises", False)
except ValueError:
    check("poll unknown job raises", True)

# sync path unaffected: handle_call without background still runs inline
calls.clear()
def fake_sync_once(prompt, repo, timeout, model, resume=None, executor="codebuddy"):
    calls.append(executor)
    return {"status": "done", "result": "同步完成", "duration_seconds": 1, "session_id": "ses_s"}
B.run_task.__globals__["_run_once"] = fake_sync_once
B._run_once = fake_sync_once
rsync = B.handle_call("workbuddy_run_task", {"type": "general", "repo_path": "/tmp",
                        "instruction": "同步路径", "executor": "opencode"})
check("sync path runs inline (no job file)",
      rsync.get("status") == "done" and "job_id" not in rsync, rsync)
B._run_once = orig

# --- 13. v2.8.1: review fixes ---
# partial_output cap on timeout results
tr = B._timeout_result(60, time.time() - 1, None, "x" * 9999, "", "codebuddy")
check("timeout partial_output capped", len(tr.get("partial_output", "")) <= 4100,
      len(tr.get("partial_output", "")))
check("timeout message mentions background", "background=true" in tr.get("message", ""), tr.get("message"))
# poll list mode is summary-only
lst = B.tool_poll_jobs({"last_n": 5})
done_jobs = [j for j in lst.get("jobs", []) if j.get("job_id") == job_id]
check("poll list summary-only (no full result)",
      done_jobs and "result" not in done_jobs[0] and "result_summary" in done_jobs[0],
      done_jobs)
# bad executor fails fast on background spawn (no job file created)
jobs_before = set(os.listdir(B.JOBS_DIR))
try:
    B.handle_call("workbuddy_run_task", {"type": "general", "repo_path": "/tmp",
                  "instruction": "x", "background": True, "executor": "typo"})
    check("bad executor rejected at spawn", False)
except ValueError:
    check("bad executor rejected at spawn", True)
check("no job file for rejected spawn", set(os.listdir(B.JOBS_DIR)) == jobs_before)

# --- 14. v2.8.2: regression fixes ---
# _classify: timeout always wins, even if result mentions 429 / SSL
for _txt in ("429 rate limit", "SSL handshake failed", "429 rate limit / SSL"):
    check("cls timeout not misclassified (%s)" % _txt,
          B._classify({"status": "timeout", "result": _txt}) == "timeout")

# run_task with resume_session + timeout: no fresh rerun, keeps partial output + session
_prev_run_once = B._run_once
B.RATE_LIMIT_MEMORY.clear()
_timeout_calls = []
def fake_timeout_resume(prompt, repo, timeout, model, resume=None, executor="codebuddy"):
    _timeout_calls.append((model, resume))
    return {"status": "timeout", "result": "429 rate limit SSL", "partial_output": "部分进度",
            "session_id": "ses_resume_timeout", "duration_seconds": 1}
B._run_once = fake_timeout_resume
r = B.run_task("p", "/tmp", 100, model="m1", fallback_chain=["m2"],
               resume="ses_prev", executor="codebuddy")
check("resume timeout no fallback/rerun", _timeout_calls == [("m1", "ses_prev")], _timeout_calls)
check("resume timeout keeps partial_output+session_id",
      r.get("status") == "timeout" and r.get("partial_output") == "部分进度"
      and r.get("session_id") == "ses_resume_timeout"
      and r.get("resume_session") == "ses_resume_timeout", r)
check("timeout result not remembered as rate limit", B.RATE_LIMIT_MEMORY == {},
      dict(B.RATE_LIMIT_MEMORY))

# run_task explicit_model bypasses RATE_LIMIT_MEMORY; non-explicit model still skips
B.RATE_LIMIT_MEMORY.clear()
B.RATE_LIMIT_MEMORY["codebuddy:m1"] = time.time() + 600
_explicit_calls = []
def fake_explicit_once(prompt, repo, timeout, model, resume=None, executor="codebuddy"):
    _explicit_calls.append(model)
    return {"status": "done", "result": "ok", "duration_seconds": 1, "session_id": "s_exp"}
B._run_once = fake_explicit_once
r = B.run_task("p", "/tmp", 100, model="m1", fallback_chain=["m2"],
               executor="codebuddy", explicit_model=True)
check("explicit model not skipped by rate-limit memory",
      _explicit_calls == ["m1"] and r.get("model") == "m1"
      and "primary_skipped" not in r, (r, _explicit_calls))
_explicit_calls.clear()
r = B.run_task("p", "/tmp", 100, model="m1", fallback_chain=["m2"],
               executor="codebuddy", explicit_model=False)
check("non-explicit model skipped by rate-limit memory",
      _explicit_calls == ["m2"] and r.get("model") == "m2"
      and r.get("primary_skipped") == "m1", (r, _explicit_calls))
B.RATE_LIMIT_MEMORY.clear()
B._run_once = _prev_run_once

# make_brief truncates a single huge line to BRIEF_MAX_CHARS with an ellipsis hint
_brief = B.make_brief("x" * 2000)
check("make_brief single long line capped",
      len(_brief) <= B.BRIEF_MAX_CHARS and "…" in _brief,
      (len(_brief), _brief[-40:]))

# --- 16.5 v2.9.1: brief_max_chars default 400 + config override (100~4000) ---
with open(B.CONFIG_PATH, "r", encoding="utf-8") as _cf:
    _orig_cfg_text = _cf.read()
_brief_default = B.make_brief("\n".join("结论%d：改动文件与验证结果 %s" % (i, "y" * 80)
                                         for i in range(30)))
check("make_brief default cap 400",
      len(_brief_default) <= 400 and "完整报告见 full_report_path" in _brief_default,
      (len(_brief_default), _brief_default[-40:]))
check("default brief_max_chars is 400",
      B.DEFAULT_CONFIG.get("brief_max_chars") == 400
      and B.load_config().get("brief_max_chars") == 400,
      B.load_config().get("brief_max_chars"))
_cfg_over = json.loads(_orig_cfg_text)
_cfg_over["brief_max_chars"] = 150
with open(B.CONFIG_PATH, "w", encoding="utf-8") as _cf:
    json.dump(_cfg_over, _cf, ensure_ascii=False, indent=2)
_brief_cfg = B.make_brief("z" * 2000)
check("configured brief_max_chars honored",
      len(_brief_cfg) <= 150 and len(_brief_cfg) > 100 and "…" in _brief_cfg,
      (len(_brief_cfg), _brief_cfg[-40:]))
_cfg_over["brief_max_chars"] = 50
with open(B.CONFIG_PATH, "w", encoding="utf-8") as _cf:
    json.dump(_cfg_over, _cf, ensure_ascii=False, indent=2)
check("brief_max_chars clamps low to 100", B.load_config().get("brief_max_chars") == 100,
      B.load_config().get("brief_max_chars"))
_cfg_over["brief_max_chars"] = 99999
with open(B.CONFIG_PATH, "w", encoding="utf-8") as _cf:
    json.dump(_cfg_over, _cf, ensure_ascii=False, indent=2)
check("brief_max_chars clamps high to 4000", B.load_config().get("brief_max_chars") == 4000,
      B.load_config().get("brief_max_chars"))
_cfg_over["brief_max_chars"] = "bad"
with open(B.CONFIG_PATH, "w", encoding="utf-8") as _cf:
    json.dump(_cfg_over, _cf, ensure_ascii=False, indent=2)
check("brief_max_chars invalid falls back to 400",
      B.load_config().get("brief_max_chars") == 400,
      B.load_config().get("brief_max_chars"))
with open(B.CONFIG_PATH, "w", encoding="utf-8") as _cf:
    _cf.write(_orig_cfg_text)

# job_id path traversal rejected by both _validate_job_id and _job_path
for _bad_id in ("../etc/passwd", "/tmp/x"):
    try:
        B._validate_job_id(_bad_id)
        check("validate_job_id rejects %s" % _bad_id, False)
    except ValueError:
        check("validate_job_id rejects %s" % _bad_id, True)
    try:
        B._job_path(_bad_id)
        check("job_path rejects %s" % _bad_id, False)
    except ValueError:
        check("job_path rejects %s" % _bad_id, True)

# poll_jobs last_n clamping to 1..20
for _i in range(21):
    B._save_job({"job_id": "clampjob-%02d" % _i, "status": "done", "type": "general",
                 "repo_path": "/tmp", "instruction": "x", "created_at": "t",
                 "created_epoch": time.time()})
_poll_neg = B.tool_poll_jobs({"last_n": -1})
_poll_big = B.tool_poll_jobs({"last_n": 999})
check("poll last_n=-1 clamps to 1", len(_poll_neg.get("jobs", [])) == 1, _poll_neg)
check("poll last_n=999 clamps to 20", len(_poll_big.get("jobs", [])) == 20,
      len(_poll_big.get("jobs", [])))

# _update_job terminal protection: cancelled cannot be overwritten by later done
B._save_job({"job_id": "term-protect", "status": "running", "type": "general",
             "repo_path": "/tmp", "instruction": "x", "created_at": "t",
             "created_epoch": time.time()})
def _set_cancelled(cur):
    cur["status"] = "cancelled"
    return cur
def _set_done(cur):
    cur["status"] = "done"
    return cur
B._update_job("term-protect", _set_cancelled)
_term = B._update_job("term-protect", _set_done)
check("terminal cancelled not overwritten by later done",
      _term.get("status") == "cancelled"
      and B._load_job("term-protect").get("status") == "cancelled", _term)

# _prune_old_jobs deletes old terminal jobs but keeps old running jobs
B._save_job({"job_id": "prune-old-running", "status": "running", "type": "general",
             "repo_path": "/tmp", "instruction": "x", "created_at": "t",
             "created_epoch": time.time()})
B._save_job({"job_id": "prune-old-done", "status": "done", "type": "general",
             "repo_path": "/tmp", "instruction": "x", "created_at": "t",
             "created_epoch": time.time()})
_old_ts = time.time() - 8 * 86400
for _jid in ("prune-old-running", "prune-old-done"):
    os.utime(B._job_path(_jid), (_old_ts, _old_ts))
B._prune_old_jobs()
check("prune keeps old running job", os.path.exists(B._job_path("prune-old-running")))
check("prune deletes old terminal job", not os.path.exists(B._job_path("prune-old-done")))

# workbuddy_set_models input validation
try:
    B.handle_call("workbuddy_set_models", {"fallback_models": "glm"})
    check("set_models rejects non-list fallback_models", False)
except ValueError:
    check("set_models rejects non-list fallback_models", True)
try:
    B.handle_call("workbuddy_set_models", {"executor": "opencode", "default_model": "auto"})
    check("set_models rejects opencode default_model auto", False)
except ValueError:
    check("set_models rejects opencode default_model auto", True)
check("invalid set_models calls leave config unchanged",
      B.load_config().get("executor") == "codebuddy")

# MCP JSON-RPC stdio entry: malformed JSON -32700, non-dict JSON -32600 (no crash)
_bridge_script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "bridge_server.py")
_proc = subprocess.run([sys.executable, _bridge_script],
                       input='{not json\n[]\nnull\n',
                       capture_output=True, text=True, timeout=15)
_resps = [json.loads(ln) for ln in _proc.stdout.splitlines() if ln.strip()]
_codes = [((r.get("error") or {}).get("code")) for r in _resps]
check("mcp malformed json -> -32700", _proc.returncode == 0 and _codes[:1] == [-32700],
      (_proc.returncode, _codes, _proc.stderr))
check("mcp non-dict json -> -32600 without crash",
      _proc.returncode == 0 and _codes[1:3] == [-32600, -32600],
      (_proc.returncode, _codes, _proc.stderr))

# --- 15. v2.9.0: contributor filter + model_rejected fallback ---
_orig_oc_models = B._opencode_models
B._opencode_models = lambda: ["opencode-go/iceman-contributor-free",
                               "opencode/iceman-free"]
_r_iceman = B.resolve_opencode_model("iceman")
check("oc fuzzy match skips contributor model",
      _r_iceman == "opencode/iceman-free", _r_iceman)
_r_iceman_explicit = B.resolve_opencode_model("iceman-contributor-free")
check("oc explicit contributor model respected",
      _r_iceman_explicit == "opencode-go/iceman-contributor-free",
      _r_iceman_explicit)
B._opencode_models = _orig_oc_models

check("cls trainingnotallowed -> model_rejected",
      B._classify({"status": "error",
                   "result": "400 Account.TrainingNotAllowed"}) == "model_rejected")
check("cls trains-on-request-data -> model_rejected",
      B._classify({"status": "error", "result":
                   "Every provider serving this model trains on request data"}) == "model_rejected")

_prev_run_once_v29 = B._run_once
B.RATE_LIMIT_MEMORY.clear()
_rej_calls = []
def fake_rejected_once(prompt, repo, timeout, model, resume=None, executor="codebuddy"):
    _rej_calls.append(model)
    if model == "m_rej":
        return {"status": "error", "result": "400 Account.TrainingNotAllowed",
                "duration_seconds": 1}
    return {"status": "done", "result": "ok 完成", "duration_seconds": 1,
            "session_id": "ses_rej_ok"}
_t_rej = time.time()
B._run_once = fake_rejected_once
_r_rej = B.run_task("p", "/tmp", 100, model="m_rej", fallback_chain=["m_ok"],
                    executor="opencode")
B._run_once = _prev_run_once_v29
check("model_rejected switches fallback immediately",
      _rej_calls == ["m_rej", "m_ok"] and _r_rej.get("status") == "done",
      (_rej_calls, _r_rej))
check("model_rejected remembered >=3600s",
      B.RATE_LIMIT_MEMORY.get("opencode:m_rej", 0) >= _t_rej + 3599,
      dict(B.RATE_LIMIT_MEMORY))
B.RATE_LIMIT_MEMORY.clear()

# --- 16. v2.9.0: cancel returns persisted session + steer_job ---
B._save_job({"job_id": "cancel-session-job", "status": "running", "pid": None,
             "type": "general", "repo_path": "/tmp", "instruction": "x",
             "session_id": "ses_cancel_persist",
             "created_at": "t", "created_epoch": time.time()})
_rc_sess = B.tool_cancel_job({"job_id": "cancel-session-job"})
check("cancel returns persisted session_id/resume_session",
      _rc_sess.get("status") == "cancelled"
      and _rc_sess.get("session_id") == "ses_cancel_persist"
      and _rc_sess.get("resume_session") == "ses_cancel_persist", _rc_sess)

_orig_spawn = B._spawn_background_job
_orig_cancel_spy = B.tool_cancel_job
_spawned_steer = []
_cancel_spy_calls = []
def _fake_spawn_steer(args, timeout):
    _spawned_steer.append((dict(args), timeout))
    return {"status": "queued", "job_id": "steer-new-job-%d" % len(_spawned_steer)}
def _spy_cancel_steer(args):
    _cancel_spy_calls.append(args.get("job_id"))
    return _orig_cancel_spy(args)
B._spawn_background_job = _fake_spawn_steer
B.tool_cancel_job = _spy_cancel_steer

B._save_job({"job_id": "steer-running-job", "status": "running", "pid": None,
             "type": "write_code", "repo_path": "/tmp", "instruction": "旧指令",
             "session_id": "ses_steer_live", "created_at": "t",
             "created_epoch": time.time(),
             "task_args": {"type": "write_code", "repo_path": "/tmp",
                           "executor": "opencode", "instruction": "旧指令完整版"}})
_r_steer_run = B.handle_call("workbuddy_steer_job", {
    "job_id": "steer-running-job", "instruction": "追加新引导"})
_st_old_steer = B._load_job("steer-running-job")
_sp_steer_args = _spawned_steer[-1][0] if _spawned_steer else {}
check("steer running cancels original job",
      _st_old_steer.get("status") == "cancelled"
      and "steer-running-job" in _cancel_spy_calls,
      (_st_old_steer, _cancel_spy_calls))
check("steer running resumes session/repo/type and combines instruction",
      _sp_steer_args.get("resume_session") == "ses_steer_live"
      and _sp_steer_args.get("repo_path") == "/tmp"
      and _sp_steer_args.get("type") == "write_code"
      and _sp_steer_args.get("executor") == "opencode"
      and "旧指令完整版" in (_sp_steer_args.get("instruction") or "")
      and "追加新引导" in (_sp_steer_args.get("instruction") or ""),
      _sp_steer_args)
check("steer running returns steered_from/resumed_session",
      _r_steer_run.get("job_id") == "steer-new-job-1"
      and _r_steer_run.get("steered_from") == "steer-running-job"
      and _r_steer_run.get("resumed_session") == "ses_steer_live", _r_steer_run)

B._save_job({"job_id": "steer-done-job", "status": "done",
             "type": "general", "repo_path": "/tmp", "instruction": "旧任务",
             "created_at": "t", "created_epoch": time.time(),
             "task_args": {"type": "general", "repo_path": "/tmp",
                           "executor": "codebuddy", "instruction": "旧任务完整版"},
             "result": {"status": "done", "session_id": "ses_steer_done",
                        "resume_session": "ses_steer_done"}})
_cancel_spy_calls.clear()
_r_steer_done = B.handle_call("workbuddy_steer_job", {
    "job_id": "steer-done-job", "instruction": "继续收尾"})
_sp_done_args = _spawned_steer[-1][0] if _spawned_steer else {}
check("steer done skips cancel and resumes session",
      "steer-done-job" not in _cancel_spy_calls
      and _sp_done_args.get("resume_session") == "ses_steer_done"
      and _sp_done_args.get("repo_path") == "/tmp"
      and _sp_done_args.get("type") == "general"
      and "继续收尾" in (_sp_done_args.get("instruction") or ""),
      (_cancel_spy_calls, _sp_done_args))
check("steer done returns steered_from/resumed_session",
      _r_steer_done.get("steered_from") == "steer-done-job"
      and _r_steer_done.get("resumed_session") == "ses_steer_done", _r_steer_done)
B._spawn_background_job = _orig_spawn
B.tool_cancel_job = _orig_cancel_spy

# --- 17. v2.9.0: maintain tool ---
B.RATE_LIMIT_MEMORY.clear()
B.RATE_LIMIT_MEMORY["opencode:diag-model"] = time.time() + 300
_diag = B.handle_call("workbuddy_maintain", {"action": "diagnose"})
_diag_cli = _diag.get("cli_binaries") or {}
check("maintain diagnose version/executor",
      _diag.get("version") == "2.9.5" and _diag.get("executor") in ("codebuddy", "opencode"),
      _diag)
check("maintain diagnose CLI probe status",
      isinstance(_diag_cli.get("codebuddy"), dict)
      and isinstance(_diag_cli.get("opencode"), dict)
      and "available" in _diag_cli.get("codebuddy", {})
      and "available" in _diag_cli.get("opencode", {}), _diag_cli)
check("maintain diagnose rate-limit/jobs/reports stats",
      any(e.get("model") == "opencode:diag-model"
          for e in _diag.get("recently_rate_limited", []))
      and isinstance((_diag.get("jobs") or {}).get("files"), int)
      and isinstance((_diag.get("jobs") or {}).get("bytes"), int)
      and isinstance((_diag.get("reports") or {}).get("files"), int)
      and isinstance((_diag.get("reports") or {}).get("bytes"), int), _diag)

B.RATE_LIMIT_MEMORY.clear()
B.RATE_LIMIT_MEMORY["opencode:clear-a"] = time.time() + 300
B.RATE_LIMIT_MEMORY["codebuddy:clear-b"] = time.time() + 300
_clr = B.handle_call("workbuddy_maintain", {"action": "clear_rate_limits"})
check("maintain clear_rate_limits empties memory + count",
      _clr.get("cleared") == 2 and B.RATE_LIMIT_MEMORY == {}, _clr)

B._save_job({"job_id": "maint-zombie-dead", "status": "running", "pid": 99999999,
             "type": "general", "repo_path": "/tmp", "instruction": "x",
             "created_at": "t", "created_epoch": time.time() - 100})
B._save_job({"job_id": "maint-zombie-fresh", "status": "running", "pid": None,
             "type": "general", "repo_path": "/tmp", "instruction": "x",
             "created_at": "t", "created_epoch": time.time()})
B._save_job({"job_id": "maint-zombie-old-done", "status": "done", "pid": 99999999,
             "type": "general", "repo_path": "/tmp", "instruction": "x",
             "created_at": "t", "created_epoch": time.time() - 100})
_rec = B.handle_call("workbuddy_maintain", {"action": "reconcile_jobs"})
_zombie_st = B._load_job("maint-zombie-dead")
check("maintain reconcile reclaims dead running job",
      "maint-zombie-dead" in _rec.get("reclaimed", [])
      and _zombie_st.get("status") == "error"
      and _zombie_st.get("error") == "worker_exited_unexpectedly", (_rec, _zombie_st))
check("maintain reconcile skips fresh spawn and terminal jobs",
      "maint-zombie-fresh" not in _rec.get("reclaimed", [])
      and "maint-zombie-old-done" not in _rec.get("reclaimed", [])
      and B._load_job("maint-zombie-fresh").get("status") == "running"
      and B._load_job("maint-zombie-old-done").get("status") == "done",
      (_rec, B._load_job("maint-zombie-fresh"), B._load_job("maint-zombie-old-done")))

_orig_jobs_dir, _orig_reports_dir = B.JOBS_DIR, B.REPORTS_DIR
_prune_jobs_dir = os.path.join(_TMP, "maint-prune-jobs")
_prune_reports_dir = os.path.join(_TMP, "maint-prune-reports")
os.makedirs(_prune_jobs_dir, exist_ok=True)
os.makedirs(_prune_reports_dir, exist_ok=True)
B.JOBS_DIR = _prune_jobs_dir
B.REPORTS_DIR = _prune_reports_dir
B._save_job({"job_id": "maint-prune-old-done", "status": "done", "type": "general",
             "repo_path": "/tmp", "instruction": "x", "created_at": "t",
             "created_epoch": time.time()})
B._save_job({"job_id": "maint-prune-old-running", "status": "running", "type": "general",
             "repo_path": "/tmp", "instruction": "x", "created_at": "t",
             "created_epoch": time.time()})
B._save_job({"job_id": "maint-prune-fresh-done", "status": "done", "type": "general",
             "repo_path": "/tmp", "instruction": "x", "created_at": "t",
             "created_epoch": time.time()})
_prune_old = time.time() - 8 * 86400
for _jid in ("maint-prune-old-done", "maint-prune-old-running"):
    os.utime(B._job_path(_jid), (_prune_old, _prune_old))
_recent_report = os.path.join(_prune_reports_dir, "recent.md")
with open(_recent_report, "w", encoding="utf-8") as _f:
    _f.write("recent")
_prune_now = time.time()
for _i in range(205):
    _rp = os.path.join(_prune_reports_dir, "old-%03d.md" % _i)
    with open(_rp, "w", encoding="utf-8") as _f:
        _f.write("old")
    _ts = _prune_now - (20 + _i) * 86400
    os.utime(_rp, (_ts, _ts))
_pr = B.handle_call("workbuddy_maintain", {"action": "prune"})
check("maintain prune removes 7d terminal jobs only",
      _pr.get("jobs_removed") == 1
      and not os.path.exists(B._job_path("maint-prune-old-done"))
      and os.path.exists(B._job_path("maint-prune-old-running"))
      and os.path.exists(B._job_path("maint-prune-fresh-done")), _pr)
check("maintain prune trims reports >14d beyond newest 200",
      _pr.get("reports_removed") == 6
      and _pr.get("reports_kept") == 200
      and os.path.exists(_recent_report)
      and not os.path.exists(os.path.join(_prune_reports_dir, "old-204.md"))
      and not os.path.exists(os.path.join(_prune_reports_dir, "old-199.md"))
      and os.path.exists(os.path.join(_prune_reports_dir, "old-198.md")), _pr)
B.JOBS_DIR, B.REPORTS_DIR = _orig_jobs_dir, _orig_reports_dir

# --- 21. v2.9.2: concurrent tools/call dispatch & notifications/cancelled ---
import io
import threading
_orig_handle_call = B.handle_call
_orig_stdin, _orig_stdout = sys.stdin, sys.stdout
try:
    _slow_started = threading.Event()
    _slow_release = threading.Event()
    _cancel_seen = threading.Event()

    def _mock_handle_call(name, args):
        if name == "mock_slow":
            _slow_started.set()
            _slow_release.wait(timeout=3)
            return {"ok": "slow"}
        if name == "mock_fast":
            return {"ok": "fast"}
        if name == "mock_cancellable":
            _slow_started.set()
            deadline = time.time() + 3
            while time.time() < deadline:
                if B._is_request_cancelled():
                    _cancel_seen.set()
                    return {"status": "cancelled"}
                time.sleep(0.02)
            return {"status": "not_cancelled"}
        return _orig_handle_call(name, args)

    B.handle_call = _mock_handle_call

    # 21a: fast ping & tool call complete while slow tool call is blocked
    _pipe_r_fd, _pipe_w_fd = os.pipe()
    _out_buf = io.StringIO()
    _order = []

    class _RecordingStdout:
        def write(self, s):
            _out_buf.write(s)
            for ln in s.splitlines():
                if ln.strip():
                    try:
                        _order.append(json.loads(ln).get("id"))
                    except Exception:
                        pass
            return len(s)
        def flush(self):
            pass

    sys.stdin = os.fdopen(_pipe_r_fd, "r", encoding="utf-8")
    sys.stdout = _RecordingStdout()
    _srv_t = threading.Thread(target=B.main, daemon=True)
    _srv_t.start()
    _pw = os.fdopen(_pipe_w_fd, "w", encoding="utf-8")
    _pw.write(json.dumps({"jsonrpc": "2.0", "id": 101, "method": "tools/call",
                          "params": {"name": "mock_slow", "arguments": {}}}) + "\n")
    _pw.flush()
    _slow_started.wait(timeout=2)
    _pw.write(json.dumps({"jsonrpc": "2.0", "id": 102, "method": "ping"}) + "\n")
    _pw.write(json.dumps({"jsonrpc": "2.0", "id": 103, "method": "tools/call",
                          "params": {"name": "mock_fast", "arguments": {}}}) + "\n")
    _pw.flush()
    _wait_fast = time.time() + 2
    while time.time() < _wait_fast and (102 not in _order or 103 not in _order):
        time.sleep(0.02)
    _fast_before_slow = (102 in _order and 103 in _order and 101 not in _order)
    _slow_release.set()
    _pw.close()
    _srv_t.join(timeout=3)
    check("concurrent tools/call: ping & fast call do not wait for slow call",
          _fast_before_slow and 101 in _order and not _srv_t.is_alive(), _order)

    # 21b: notifications/cancelled sets request cancel_event and suppresses response
    _slow_started.clear()
    _cancel_seen.clear()
    _pipe_r2, _pipe_w2 = os.pipe()
    _out_buf2 = io.StringIO()
    _ids2 = []

    class _RecordingStdout2:
        def write(self, s):
            _out_buf2.write(s)
            for ln in s.splitlines():
                if ln.strip():
                    try:
                        _ids2.append(json.loads(ln).get("id"))
                    except Exception:
                        pass
            return len(s)
        def flush(self):
            pass

    sys.stdin = os.fdopen(_pipe_r2, "r", encoding="utf-8")
    sys.stdout = _RecordingStdout2()
    _srv_t2 = threading.Thread(target=B.main, daemon=True)
    _srv_t2.start()
    _pw2 = os.fdopen(_pipe_w2, "w", encoding="utf-8")
    _pw2.write(json.dumps({"jsonrpc": "2.0", "id": 201, "method": "tools/call",
                           "params": {"name": "mock_cancellable", "arguments": {}}}) + "\n")
    _pw2.flush()
    _slow_started.wait(timeout=2)
    _pw2.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled",
                           "params": {"requestId": 201}}) + "\n")
    _pw2.flush()
    _cancel_seen.wait(timeout=2)
    _pw2.close()
    _srv_t2.join(timeout=3)
    check("notifications/cancelled aborts in-flight request & suppresses response",
          _cancel_seen.is_set() and 201 not in _ids2 and not _srv_t2.is_alive(),
          (_cancel_seen.is_set(), _ids2))
finally:
    B.handle_call = _orig_handle_call
    sys.stdin, sys.stdout = _orig_stdin, _orig_stdout

# --- 22. v2.9.3: relative 429 cooldown, shared rate_limits.json, auto switch-back ---
check("DEFAULT_CONFIG opencode_prefer_free_when_available defaults True",
      B.DEFAULT_CONFIG.get("opencode_prefer_free_when_available") is True,
      B.DEFAULT_CONFIG.get("opencode_prefer_free_when_available"))

_t_rel = time.time()
_p_ms = B.parse_rate_limit_reset('{"error":"rate limited","retryAfterMs":30500}')
check("reset parse retryAfterMs -> now+30.5s",
      _p_ms is not None and abs(_p_ms - (_t_rel + 30.5)) < 3,
      (None if _p_ms is None else _p_ms - _t_rel))
_t_rel = time.time()
_p_after = B.parse_rate_limit_reset('{"retry_after": 73}')
check("reset parse retry_after seconds -> now+73s",
      _p_after is not None and abs(_p_after - (_t_rel + 73)) < 3,
      (None if _p_after is None else _p_after - _t_rel))
_t_rel = time.time()
_p_hdr = B.parse_rate_limit_reset("HTTP 429\r\nRetry-After: 30\r\n")
check("reset parse Retry-After header seconds",
      _p_hdr is not None and abs(_p_hdr - (_t_rel + 30)) < 3,
      (None if _p_hdr is None else _p_hdr - _t_rel))
_t_rel = time.time()
_p_clamp = B.parse_rate_limit_reset('{"retryAfterMs": 1000}')
check("reset parse relative cooldown clamps to >=5s",
      _p_clamp is not None and abs(_p_clamp - (_t_rel + 5)) < 3,
      (None if _p_clamp is None else _p_clamp - _t_rel))

# multi-level cooldown skip: free+ds4.1 cooling -> glm; expiries switch back immediately
_prev_run_once_v293 = B._run_once
B.RATE_LIMIT_MEMORY.clear()
_models_seen = []
def fake_switch_once(prompt, repo, timeout, model, resume=None, executor="codebuddy"):
    _models_seen.append(model)
    return {"status": "done", "result": "ok 完成", "duration_seconds": 1, "session_id": "s_sw"}
B._run_once = fake_switch_once
_FREE = B.OPENCODE_FREE_MODEL
_DS = B.OPENCODE_DS41_MODEL
_GLM = "opencode-go/glm-5.3-flash"
_now = time.time()
B._remember_rate_limit("opencode:" + _FREE, {"result": "rate limit exceeded"}, 600)
B._remember_rate_limit("opencode:" + _DS, {"result": "rate limit exceeded"}, 600)
_models_seen.clear()
B.run_task("p", "/tmp", 100, model=_FREE, fallback_chain=[_DS, _GLM],
           executor="opencode", explicit_model=False)
check("multi-level cooldown free+ds -> temporary glm",
      _models_seen == [_GLM], _models_seen)

B.RATE_LIMIT_MEMORY["opencode:" + _DS] = time.time() - 1  # ds4.1 cooldown expired
_models_seen.clear()
B.run_task("p", "/tmp", 100, model=_FREE, fallback_chain=[_DS, _GLM],
           executor="opencode", explicit_model=False)
check("ds4.1 cooldown expiry switches back to ds4.1 immediately",
      _models_seen == [_DS], _models_seen)

B.RATE_LIMIT_MEMORY["opencode:" + _FREE] = time.time() - 1  # free cooldown expired
_models_seen.clear()
B.run_task("p", "/tmp", 100, model=_FREE, fallback_chain=[_DS, _GLM],
           executor="opencode", explicit_model=False)
check("free cooldown expiry switches back to free immediately",
      _models_seen == [_FREE], _models_seen)
B.RATE_LIMIT_MEMORY.clear()

# explicit ds4.1 with free available -> free first; free 429 -> seamless ds4.1, keep resume_session
_explicit_seq = []
def fake_prefer_once(prompt, repo, timeout, model, resume=None, executor="codebuddy"):
    _explicit_seq.append((model, resume))
    if model == _FREE:
        return {"status": "error",
                "result": "429 rate limit exceeded retryAfter: 30",
                "duration_seconds": 1}
    return {"status": "done", "result": "ok 完成", "duration_seconds": 1,
            "session_id": "ses_ds_ok"}
B._run_once = fake_prefer_once
_t_pref = time.time()
_r_pref = B.run_task("p", "/tmp", 100, model=_DS, fallback_chain=[_GLM],
                     resume="ses_keep", executor="opencode", explicit_model=True)
check("explicit ds4.1 prefers recovered/available free first",
      len(_explicit_seq) == 2 and _explicit_seq[0] == (_FREE, "ses_keep")
      and _explicit_seq[1] == (_DS, "ses_keep"),
      _explicit_seq)
check("free 429 falls back to ds4.1 seamlessly without losing resume_session",
      _r_pref.get("status") == "done" and _r_pref.get("model") == _DS
      and _r_pref.get("resumed_session") is True,
      _r_pref)
check("free 429 retryAfter remembered ~30s in rate-limit memory",
      abs((B.RATE_LIMIT_MEMORY.get("opencode:" + _FREE, 0)) - (_t_pref + 30)) < 5,
      B.RATE_LIMIT_MEMORY)
B._run_once = _prev_run_once_v293
B.RATE_LIMIT_MEMORY.clear()

# rate_limits.json cross-process persistence + expired cleanup + clear_rate_limits sync
_persist_path = os.path.join(_TMP, "rate_limits.json")
_future_exp = time.time() + 600
with open(_persist_path, "w", encoding="utf-8") as _rf:
    json.dump({"opencode:" + _FREE: _future_exp,
               "opencode:expired-model": time.time() - 10}, _rf)
dict.clear(B.RATE_LIMIT_MEMORY)  # simulate a fresh worker process memory
B._load_rate_limits()
with open(_persist_path, "r", encoding="utf-8") as _rf:
    _persist_data = json.load(_rf)
check("rate_limits.json shared across processes (load restores unexpired entries)",
      abs(B.RATE_LIMIT_MEMORY.get("opencode:" + _FREE, 0) - _future_exp) < 1
      and "opencode:expired-model" not in B.RATE_LIMIT_MEMORY,
      (dict(B.RATE_LIMIT_MEMORY), _persist_data))
check("expired entries auto-removed from rate_limits.json on read",
      "opencode:expired-model" not in _persist_data
      and abs(_persist_data.get("opencode:" + _FREE, 0) - _future_exp) < 1,
      _persist_data)
B.RATE_LIMIT_MEMORY["codebuddy:clear-file"] = time.time() + 300
_clr_file = B.handle_call("workbuddy_maintain", {"action": "clear_rate_limits"})
with open(_persist_path, "r", encoding="utf-8") as _rf:
    _clear_data = json.load(_rf)
check("clear_rate_limits clears memory and rate_limits.json together",
      _clr_file.get("count") == 2 and B.RATE_LIMIT_MEMORY == {}
      and _clear_data == {}, (_clr_file, _clear_data))
B.RATE_LIMIT_MEMORY.clear()

# --- 23. v2.9.4: Phanthy Code Launcher (pcl) routing in opencode chain ---
_P1 = "opencode/deepseek-v4.1-flash-free"
_P2 = "phanthy_launcher_compatible/deepseek-v4.1-flash-1214"
_P3 = "opencode-go/deepseek-v4.1-flash"
_P4 = "phanthy_launcher_compatible/glm-5.3-flash"
_P5 = "opencode-go/glm-5.3-flash"
_PCHAIN = [_P2, _P3, _P4, _P5]

check("pcl DEFAULT_CONFIG opencode default model",
      B.DEFAULT_CONFIG.get("opencode_default_model") == _P1,
      B.DEFAULT_CONFIG.get("opencode_default_model"))
check("pcl DEFAULT_CONFIG opencode fallback chain (4 models)",
      B.DEFAULT_CONFIG.get("opencode_fallback_models") == _PCHAIN,
      B.DEFAULT_CONFIG.get("opencode_fallback_models"))
check("pcl _is_phanthy_model phanthy_launcher id",
      B._is_phanthy_model(_P2) and B._is_phanthy_model(_P4))
check("pcl _is_phanthy_model pcl shorthand",
      B._is_phanthy_model("pcl:deepseek-v4.1-flash-1214")
      and B._is_phanthy_model("pcl:Phai-A1"))
check("pcl _is_phanthy_model rejects normal opencode ids",
      not B._is_phanthy_model(_P1) and not B._is_phanthy_model(_P3)
      and not B._is_phanthy_model("pcl:"))
check("pcl resolve pcl shorthand -> compatible/<name>",
      B.resolve_opencode_model("pcl:deepseek-v4.1-flash-1214") == _P2
      and B.resolve_opencode_model("pcl:glm-5.3-flash") == _P4,
      (B.resolve_opencode_model("pcl:deepseek-v4.1-flash-1214"),
       B.resolve_opencode_model("pcl:glm-5.3-flash")))
check("pcl resolve phanthy_launcher full id passthrough",
      B.resolve_opencode_model(_P2) == _P2
      and B.resolve_opencode_model("phanthy_launcher_compatible/Phai-A1")
      == "phanthy_launcher_compatible/Phai-A1")

# _run_once command construction: phanthy -> pcl opencode, PATH augmented; normal -> opencode direct
_cap = {}
def _fake_pcl_popen(cmd, **kw):
    _cap["cmd"] = list(cmd)
    _cap["kw"] = dict(kw)
    return FakeProc(ndjson)
_prev_popen_v294 = B.subprocess.Popen
_prev_run_once_before_real = B._run_once
B._run_once = _REAL_RUN_ONCE
_prev_pcl_bin = B._pcl_bin
_prev_oc_bin = B._opencode_bin
_prev_env_path = os.environ.get("PATH", "")
B.subprocess.Popen = _fake_pcl_popen
B._pcl_bin = lambda: "/fake/pcl"
B._opencode_bin = lambda: "/fake/opencode"
os.environ["PATH"] = "/usr/bin:/bin"
try:
    _r_pcl = B._run_once("hi", "/tmp", 60,
                          model="pcl:deepseek-v4.1-flash-1214",
                          executor="opencode")
    _pcl_cmd = _cap.get("cmd") or []
    _pcl_env = (_cap.get("kw") or {}).get("env") or {}
    _pcl_path = (_pcl_env.get("PATH") or "").split(os.pathsep)
    check("pcl _run_once phanthy uses [pcl, opencode, run --standalone ...]",
          _pcl_cmd[:5] == ["/fake/pcl", "opencode", "run", "--standalone", "--auto"]
          and "--archived" in _pcl_cmd
          and _pcl_cmd[_pcl_cmd.index("--format") + 1] == "json"
          and _pcl_cmd[_pcl_cmd.index("--model") + 1] == _P2
          and _r_pcl.get("status") == "done",
          (_pcl_cmd, _r_pcl))
    check("pcl _run_once env PATH starts with opencode/local bins",
          _pcl_path[:2] == [os.path.expanduser("~/.opencode/bin"),
                            os.path.expanduser("~/.local/bin")]
          and "/usr/bin" in _pcl_path,
          _pcl_path)
    _cap.clear()
    _r_oc = B._run_once("hi", "/tmp", 60, model=_P1, executor="opencode")
    _oc_cmd = _cap.get("cmd") or []
    check("pcl normal opencode still invokes opencode directly (no pcl env, no --standalone)",
          _oc_cmd[:2] == ["/fake/opencode", "run"]
          and "--standalone" not in _oc_cmd
          and (_cap.get("kw") or {}).get("env") is None
          and _r_oc.get("status") == "done",
          (_oc_cmd, (_cap.get("kw") or {}).get("env")))
    # missing pcl binary surfaces pcl CLI not found error
    _cap.clear()
    B._pcl_bin = lambda: None
    _r_nopcl = B._run_once("hi", "/tmp", 60, model=_P2, executor="opencode")
    check("pcl _run_once missing pcl -> error pcl CLI not found",
          _r_nopcl.get("status") == "error"
          and "pcl cli not found" in (_r_nopcl.get("message") or "").lower()
          and not _cap,
          _r_nopcl)
finally:
    os.environ["PATH"] = _prev_env_path
    B.subprocess.Popen = _prev_popen_v294
    B._run_once = _prev_run_once_before_real
    B._pcl_bin = _prev_pcl_bin
    B._opencode_bin = _prev_oc_bin

# model_rejected classification for pcl/phanthy failure texts
for _txt in ("Invalid model reference: phanthy_launcher_compatible/x",
             "pcl CLI not found. Install Phanthy Code Launcher",
             "Phanthy 未登录，请先登录",
             "积分不足 insufficient balance",
             "HTTP 402 payment required",
             "missing_or_expired_plan",
             "免费用户不支持使用 CLI，请升级到付费套餐后重试。",
             "provider.quota"):
    check("pcl classify model_rejected: " + _txt[:24],
          B._classify({"status": "error", "result": _txt}) == "model_rejected",
          B._classify({"status": "error", "result": _txt}))

check("version SERVER_VERSION is 2.9.5", B.SERVER_VERSION == "2.9.5",
      B.SERVER_VERSION)

# free-plan 402 (Phanthy CLI) -> model_rejected cooldown + seamless fallback
_prev_run_once_v295 = B._run_once
B.RATE_LIMIT_MEMORY.clear()
B.RATE_LIMIT_MEMORY["opencode:" + _P1] = time.time() + 600
_plan_calls = []
def _fake_plan_fb_once(prompt, repo, timeout, model, resume=None, executor="codebuddy"):
    _plan_calls.append(model)
    if model == _P2:
        return {"status": "error", "duration_seconds": 1,
                "result": "HTTP 402 missing_or_expired_plan: 免费用户不支持使用 CLI，"
                          "请升级到付费套餐后重试。 provider.quota"}
    return {"status": "done", "result": "ok 完成", "duration_seconds": 1,
            "session_id": "ses_plan_fb"}
B._run_once = _fake_plan_fb_once
_t_plan = time.time()
_r_plan = B.run_task("p", "/tmp", 100, model=_P1, fallback_chain=_PCHAIN,
                     executor="opencode", explicit_model=False)
check("pcl 402 missing_or_expired_plan -> fallback P2->P3",
      _plan_calls == [_P2, _P3] and _r_plan.get("status") == "done"
      and _r_plan.get("model") == _P3,
      (_plan_calls, _r_plan))
check("pcl 402 remembered cooldown >=3600s",
      B.RATE_LIMIT_MEMORY.get("opencode:" + _P2, 0) >= _t_plan + 3599,
      dict(B.RATE_LIMIT_MEMORY))

# phanthy ECONNREFUSED: skip retries, fast-forward to next fallback model
B.RATE_LIMIT_MEMORY.clear()
B.RATE_LIMIT_MEMORY["opencode:" + _P1] = time.time() + 600
_econ_calls = []
def _fake_econ_once(prompt, repo, timeout, model, resume=None, executor="codebuddy"):
    _econ_calls.append(model)
    if model == _P2:
        return {"status": "error", "duration_seconds": 1,
                "result": "Error: connect ECONNREFUSED 127.0.0.1:4096"}
    return {"status": "done", "result": "ok 完成", "duration_seconds": 1,
            "session_id": "ses_econ_fb"}
B._run_once = _fake_econ_once
_r_econ = B.run_task("p", "/tmp", 100, model=_P1, fallback_chain=_PCHAIN,
                     executor="opencode", explicit_model=False)
check("pcl phanthy ECONNREFUSED fast-forwards P2->P3 without retries",
      _econ_calls == [_P2, _P3] and _r_econ.get("status") == "done"
      and _r_econ.get("model") == _P3,
      (_econ_calls, _r_econ))

B._run_once = _prev_run_once_v295
B.RATE_LIMIT_MEMORY.clear()

# pcl CLI not found / Invalid model reference auto-fallback to next model
def _cool_v294(models, seconds):
    for _m in models:
        B._remember_rate_limit("opencode:" + _m, {"result": "rate limit exceeded"}, seconds)

_prev_run_once_v294 = B._run_once
B.RATE_LIMIT_MEMORY.clear()
_cool_v294([_P1], 600)
_fb_calls = []
def _fake_pcl_fb_once(prompt, repo, timeout, model, resume=None, executor="codebuddy"):
    _fb_calls.append(model)
    if model == _P2:
        return {"status": "error", "result": "pcl CLI not found. Install Phanthy Code Launcher.",
                "duration_seconds": 1}
    return {"status": "done", "result": "ok 完成", "duration_seconds": 1,
            "session_id": "ses_pcl_fb"}
B._run_once = _fake_pcl_fb_once
_r_pcl_fb = B.run_task("p", "/tmp", 100, model=_P1, fallback_chain=_PCHAIN,
                       executor="opencode", explicit_model=False)
check("pcl CLI not found -> model_rejected auto fallback to next (P2->P3)",
      _fb_calls == [_P2, _P3] and _r_pcl_fb.get("status") == "done"
      and _r_pcl_fb.get("model") == _P3,
      (_fb_calls, _r_pcl_fb))
B.RATE_LIMIT_MEMORY.clear()
_cool_v294([_P1, _P2, _P3], 600)
_fb_calls.clear()
def _fake_invalid_ref_once(prompt, repo, timeout, model, resume=None, executor="codebuddy"):
    _fb_calls.append(model)
    if model == _P4:
        return {"status": "error", "result": "Invalid model reference: phanthy_launcher_compatible/glm-5.3-flash",
                "duration_seconds": 1}
    return {"status": "done", "result": "ok 完成", "duration_seconds": 1,
            "session_id": "ses_pcl_fb2"}
B._run_once = _fake_invalid_ref_once
_r_pcl_fb2 = B.run_task("p", "/tmp", 100, model=_P1, fallback_chain=_PCHAIN,
                        executor="opencode", explicit_model=False)
check("pcl Invalid model reference -> model_rejected auto fallback to next (P4->P5)",
      _fb_calls == [_P4, _P5] and _r_pcl_fb2.get("status") == "done"
      and _r_pcl_fb2.get("model") == _P5,
      (_fb_calls, _r_pcl_fb2))
B.RATE_LIMIT_MEMORY.clear()

# full 5-level chain: skip cooling prefixes, then auto switch back on expiry
_seen_v294 = []
def _fake_chain_once(prompt, repo, timeout, model, resume=None, executor="codebuddy"):
    _seen_v294.append(model)
    return {"status": "done", "result": "ok 完成", "duration_seconds": 1,
            "session_id": "ses_chain"}
B._run_once = _fake_chain_once

for _cooled, _expected in (
    ([_P1], [_P2]),
    ([_P1, _P2], [_P3]),
    ([_P1, _P2, _P3], [_P4]),
    ([_P1, _P2, _P3, _P4], [_P5]),
):
    B.RATE_LIMIT_MEMORY.clear()
    _cool_v294(_cooled, 600)
    _seen_v294.clear()
    B.run_task("p", "/tmp", 100, model=_P1, fallback_chain=_PCHAIN,
               executor="opencode", explicit_model=False)
    check("pcl 5-level skip %d cooling -> %s" % (len(_cooled), _expected[0]),
          _seen_v294 == _expected, (_cooled, _seen_v294))

# any higher-priority expiry switches back immediately (P2 before P5, then P1 top)
B.RATE_LIMIT_MEMORY.clear()
_cool_v294([_P1, _P2, _P3, _P4], 600)
_seen_v294.clear()
B.run_task("p", "/tmp", 100, model=_P1, fallback_chain=_PCHAIN,
           executor="opencode", explicit_model=False)
check("pcl all higher cooling -> P5", _seen_v294 == [_P5], _seen_v294)
B.RATE_LIMIT_MEMORY["opencode:" + _P2] = time.time() - 1
_seen_v294.clear()
B.run_task("p", "/tmp", 100, model=_P1, fallback_chain=_PCHAIN,
           executor="opencode", explicit_model=False)
check("pcl P2 expiry -> immediate switch back to P2", _seen_v294 == [_P2], _seen_v294)
B.RATE_LIMIT_MEMORY["opencode:" + _P1] = time.time() - 1
_seen_v294.clear()
B.run_task("p", "/tmp", 100, model=_P1, fallback_chain=_PCHAIN,
           executor="opencode", explicit_model=False)
check("pcl P1 expiry -> immediate switch back to top P1", _seen_v294 == [_P1], _seen_v294)

B._run_once = _prev_run_once_v294
B.RATE_LIMIT_MEMORY.clear()

print("\nPASS %d / FAIL %d" % (len(PASS), len(FAIL)))
for f in FAIL: print("  FAIL:", f)


class BridgeRegressionTests(unittest.TestCase):
    def test_all_checks_pass(self):
        self.assertEqual(FAIL, [], "failed checks: %r" % (FAIL,))


if __name__ == "__main__":
    sys.exit(1 if FAIL else 0)
